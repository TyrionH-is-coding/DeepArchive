"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const data = JSON.parse($("data").textContent);
  const books = new Map(data.items.map(r => [r.id, r]));
  const tabs = {
    P0: ["正式书架", "只列已核对现行书系和正文完整性的 PDF。同书系可能有多次印刷，点「核对依据」查看书内版次、对照结果和适用范围。"],
    gap: ["缺书清单", "其中 "+data.located_gap+" 册可直接前往国家平台的逐册页面。平台可能要求登录。阅读入口和候选文件均未计入正式整册。"],
    P1: ["待核文件", "按文件计数，含同书不同副本、尚无法配对的资料。疑似旧版、缺页和拆分件均不补正式馆藏。"],
    removed: ["已删旧版", "下列旧文件已移除。每条记录保留范围、书内依据、摘要及替代新版。"],
    P2: ["旧版隔离", "已识别的旧版，暂缺同范围的已核新版或替换依据。原件退出正式书架，保留追溯记录。"],
    P3: ["其他资料", "按来源和类型归组，包含章节、目录、配套资料及目标学科范围外的 PDF。"]
  };
  const labels = {P0:"现行整册", P1:"待核", P2:"历史版", removed:"已删除", review:"有候选", missing:"未收新版"};
  const roles = {full:"其他整册", catalog:"书目目录", price_catalog:"核价目录", excerpt:"节选", companion:"配套资料", chapter:"章节", reference:"参考资料"};
  const colors = ["#a64a36","#32588f","#177466","#86559d","#915a0e","#4a722e","#9c4a49","#886531","#386d7c","#75537a"];
  const perPage = 24;
  let tab = "P0", chosen = "", page = 0;
  const rows = {gap:data.goals.filter(r => r.state !== "current"), removed:data.retired, P3:data.other};
  for (const id of ["P0", "P1", "P2"]) rows[id] = data.items.filter(r => r.tab === id);
  function el(tag, value, cls) {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = value;
    if (cls) node.className = cls;
    return node;
  }
  function button(name, click, cls) {
    const b = el("button", name, cls);
    b.type = "button";
    b.onclick = click;
    return b;
  }
  function link(label, url) {
    if (!url || !/^(?:https?:\/\/|\.\.\/objects\/sha256\/[a-f0-9/]+\.pdf$)/i.test(url)) return el("span", label);
    const a = el("a", label);
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  }
  function options(id, label, values) {
    const select = $(id);
    select.replaceChildren(new Option(label, ""));
    for (const pair of values) select.add(new Option(pair[1], pair[0]));
  }
  const join = (...values) => [...new Set(values.filter(Boolean))].join("　·　");
  const size = n => (n / 1048576).toFixed(1) + " MiB";
  const series = r => (r.label || r.series || "").split("-")[0];
  const sys = r => r.system ? r.system + (r.system.endsWith("制") ? "" : "制") : "";
  const region = r => (r.regions || []).map(x => x.name).join(" ");
  const norm = v => String(v || "").normalize("NFKC").toLowerCase().replace(/[·•\s（）()【】\-_]/g,"");
  const delivery = r => ({saved:"菜单原件已收", restricted:"该附件受限", unavailable:"原件待巡检", superseded:"旧件已替换"})[r.spec?.status] || "";
  const textIndex = new Map();
  for (const r of [...data.items, ...rows.gap, ...rows.removed]) {
    const level = "一二三四五六七八九".indexOf((r.grade || "")[0]) + 1;
    const short = r.grade && r.unit ? r.grade.slice(0,1) + r.unit.slice(0,1) : "";
    textIndex.set(r, norm([r.name, r.subject, r.grade, r.stage, r.publisher, series(r), r.series,
      r.system, r.official, r.edition, r.unit, r.basis, r.id, r.scope, short, r.label, r.author, r.editor, r.printing, r.extra_label,
      r.cover_note, r.print_month, r.imprint_note && "未列印次", r.spec?.updated, r.menu_check, delivery(r), r.successor_publisher, r.reading?.platform_id, r.reading?.cross?.label, r.print_confirmed ? "已核印次" : "", r.blank_imprint ? "印次留白" : "",
      level ? level + "年级" : "", level ? level + short.slice(1) : "",
      r.subject === "道德与法治" ? "道法" : "", ...(r.isbn || []), r.personal_only ? "本人 个人学习 请勿外传" : "", ...(r.source || []).map(x => x.name),
      region(r), ...(r.national || []).map(x => x.name)].filter(Boolean).join("|")));
  }
  function modal(title) {
    $("modal-title").textContent = title;
    $("detail").replaceChildren();
    if (!$("modal").open) $("modal").showModal();
    $("modal").scrollTop = 0;
    return $("detail");
  }
  $("close").onclick = () => $("modal").close();
  $("modal").addEventListener("click", e => {
    if (e.target !== $("modal")) return;
    const rect = e.target.getBoundingClientRect();
    if (e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom) e.target.close();
  });
  function stats() {
    const panel = modal("本轮目标与收录范围");
    panel.append(el("p", "国家中小学智慧教育平台目标共 "+data.platform_count+" 册。义务教育限明示按 2022 年版课标修订的教材，高中限普通高中教科书的必修与选择性必修模块。"));
    if (data.stats.also_listed) panel.append(el("p","另有 "+data.stats.also_listed+" 条联合出版的同册异名入口，已合并计数。"));
    if (data.located) panel.append(el("p","其中 "+data.located+" 册由公开目录定位到平台单册编号。入口只供查书，打开、登录及下载条件需以平台实际提示为准。"));
    if (data.stats.menu_count) panel.append(el("p","另有 "+data.stats.menu_count+" 项可对照公开菜单的页数和字节数。大小相同不能证明文件相同，合封、留白或重排也会造成页数不同。"));
    if (data.stats.menu_error) panel.append(el("p","公开下载菜单校验未通过，暂不显示标称页数。"));
    if (data.stats.reading_error) panel.append(el("p","逐册链接暂未展示，目录校验未通过。"));
    if (data.impressions || data.blank_imprint) panel.append(el("p","正式书架中 "+data.impressions+" 册已核对版权页印次，其中 "+data.printed_this_year+" 册为本学期所在年份印刷。另有 "+data.blank_imprint+" 册印次栏留白，"+data.no_print_line+" 册电子本出版栏未列印次。核过本册印次也不代表已经证实为最新印刷。"));
    if (data.missing_cover) panel.append(el("p","候选中有 "+data.missing_cover+" 份已核正文但缺外封，在待核区搜索“缺外封”可直接打开。"));
    if (data.menu_states) {
      const m = data.menu_states;
      panel.append(el("p","公开菜单有 "+(m.saved || 0)+" 项已保存原件，"+(m.restricted || 0)+" 项访问受限，"+(m.untried || 0)+" 项尚未从该菜单取得。部分书已从其他渠道入藏。"));
    }
    if (data.revision_extra) panel.append(el("p","国家修订目录另补收 "+data.revision_extra+" 册，已核对主编、书号、版权页和学制，单独列出，不计为平台收录或地区选用。"));
    if (data.selection_extra) panel.append(el("p","按当季选用目录另补收 "+data.selection_extra+" 册，已核对书内审定、学制、出版者、年级和装订形式。学校清单仅证明该校选用。"));
    if (data.publisher_extra) panel.append(el("p","另有 "+data.publisher_extra+" 册由出版社直接补收，已核对书内版权页和修订说明。单独标明出处，未作为当季地区选用。"));
    const table = el("table", undefined, "summary");
    const line = (vals, tag) => {
      const tr = el("tr");
      for (const v of vals) tr.append(el(tag, v));
      table.append(tr);
    };
    line(["学科", "已收", "待核", "未收", "合计"], "th");
    const sums = [0,0,0,0];
    for (const s of data.subjects) {
      const t = data.totals[s];
      const values = [t.current || 0, t.review || 0, t.missing || 0];
      values.push(values[0]+values[1]+values[2]);
      values.forEach((v,i) => sums[i] += v);
      line([s, ...values], "td");
    }
    line(["合计", ...sums], "th");
    panel.append(table, el("h3","怎么判断版本"), el("p","按出版者、学制、册次、书系和书内审定或修订信息核对。现行书系可以有多个印次。出版社目录、价格或学校线索各自列出，适用范围以原文为准。"),
      el("p","本轮按书目号计数，每条最多计一册。全国所有教材、各地实际选用和最新印次的总量仍须分别核对。", "subtle"));
    if (data.unavailable) panel.append(el("p", data.unavailable+" 份原件暂时不可用，已移出正式书架。"));
  }
  $("stats").onclick = $("sum").onclick = stats;
  function detail(r) {
    const panel = modal(r.name);
    function field(label, value) {
      if (value) panel.append(el("h3",label), el("p",String(value).replace(/；/g,"。")));
    }
    function references(label, list) {
      if (!list || !list.length) return;
      panel.append(el("h3",label));
      for (const x of list) panel.append(link(x.name,x.url));
    }
    function related(title, id) {
      const target = books.get(id);
      if (!target) return;
      panel.append(el("p"));
      panel.append(button(join(title,target.name,target.pages && target.pages+" 页",target.source[0]?.name),
        () => detail(target), "control"));
    }
    panel.append(el("p",join(r.stage,sys(r),series(r),r.publisher,r.edition),"subtle"));
    if (r.path) panel.append(link(join(r.tab === "P0" ? "打开整册 PDF" : "查看待核文件",r.pages+" 页",size(r.bytes)),r.path));
    field(r.extra ? r.extra_label+"题名" : "国家平台题名", r.official);
    if (r.reading?.url) {
      const u = r.reading;
      panel.append(link("国家平台逐册入口 ↗",u.url), el("p","公开目录提供的阅读定位，可能需要登录。","subtle"));
      field("国家平台内容编号",u.platform_id);
      panel.append(link("六一我能 · 目录第 "+u.line+" 项 ↗",u.reference));
      if (u.cross) panel.append(link("EduGraph · "+u.cross.label+" · 第 "+u.cross.line+" 项 ↗",u.cross.reference));
    }
    if (r.spec?.pages) {
      const s = r.spec;
      field("公开下载目录", join(s.pages+" 页",size(s.size),delivery(r) || "未核验此项交付",s.updated+" 更新"));
      field("与本机文件对照",r.menu_check);
      panel.append(link("查看公开书目 ↗",s.page),el("p","目录更新时间不表示版次。页数会受合封、留白和排版影响。","subtle"));
    }
    if (r.reader) panel.append(link(r.extra ? (r.publisher_ref?.layer ? "本学年用书目录 ↗" : r.publisher_ref?.row_id ? "国家修订目录 ↗" : "出版社下载目录 ↗") : "国家平台筛选入口 ↗",r.reader));
    if (!r.extra && r.publisher_ref?.page) panel.append(link("出版社下载目录 ↗",r.publisher_ref.page));
    field("主编",r.author);
    if (r.editor && r.editor !== r.author) field("平台标注的主编",r.editor);
    field("书内 ISBN",r.isbn?.join(" / "));
    field(r.print_confirmed ? "版权页印次已核对" : "版次和印次",r.blank_imprint ? "印次栏留白，按书内审定与修订标识核对。" : r.printing || r.imprint_note || r.edition_note || (r.tab === "P0" && "未单独核定印次"));
    field("装订情况",join(r.cover_note,r.binding));
    if (r.alignment?.pages) field("按顺序对应",r.alignment.pages+" 页，"+(r.alignment.method ? "根据版面图像" : "根据正文片段")+"比对。");
    if (r.visual_checks?.length) for (const x of r.visual_checks) field("实物核对 · 第 "+x.page+" 页",x.basis);
    if (r.historical_reviews) field("历史目录",r.historical_reviews+" 条过往学期的配对保留在档案中，未作为现行地区选用依据。");
    field("删除范围",r.scope);
    field("替代版本出版社",r.successor_publisher);
    if (r.price?.locator) field("发行表核对",join(r.price.locator,r.price.title,r.price.sheets && r.price.sheets+" 印张"));
    if (r.first && r.first !== r.alternate) field("当时替代文件的摘要",r.first);
    field("适用范围依据",r.scope_basis);
    if (r.page_pairs) field("两份 PDF 对读页（旧→新，共 "+r.changes+" 处）", r.page_pairs);
    field(r.tab === "removed" ? "旧版识别依据" : "核查情况", r.reason);
    field(r.tab === "removed" ? "替代版本证据" : "书内证据", r.basis);
    field("核查方式",join(r.checks,r.rendered && ("已渲染 "+r.rendered+" 页")));
    field("差异记录",r.comparison);
    if (r.collation) {
      const c = r.collation;
      field("逐处正文核对", "在 "+c.total+" 处待比对修改中，命中较早文字 "+c.earlier+" 处，较晚文字 "+c.later+" 处。对照表用于区分两批文本，无法单独确定印次。");
      field("命中较早写法的 PDF 页码", c.old_pages.join("、"));
      field("命中较晚写法的 PDF 页码", c.new_pages.join("、"));
      if (r.checked_differences?.length) {
        panel.append(el("h3","较早命中的逐页复核"));
        for (const row of r.checked_differences) {
          panel.append(el("p","第 "+row.group+" 组，机器命中本册第 "+row.page+" 页。核对本册第 "+row.actual+" 页与公开对照第 "+row.reference_page+" 页后排除。"+row.basis));
        }
      }
      panel.append(link("查看公开改动清单 ↗", c.url));
    }
    references("交叉核对资料",r.comparisons);
    if (r.tab === "gap") {
      field("本地状态",r.state === "review" ? "本地有候选，尚未确认新版整册。" : "尚无已配对的新版整册。");
      for (const id of r.candidates) related("查看候选",id);
    }
    if (r.alternate) related(r.tab === "removed" ? "查看替代新版" : "查看已收文件",r.alternate);
    references("国家课程目录及依据",r.national);
    references("地区或学校记录，具体范围见原文",r.regions);
    references("换版说明",r.notices);
    if (r.source) {
      panel.append(el("h3","原件来源与使用条件"));
      for (const x of r.source) {
        panel.append(link(x.name,x.url));
        if (x.rights) panel.append(el("p",x.rights,"subtle"));
      }
    }
    if (r.at) field("删除记录",join(new Date(r.at).toLocaleString("zh-CN"),size(r.bytes)));
    panel.append(el("h3",r.tab === "gap" ? "书目号" : "文件 SHA-256"),el("code",r.id));
  }
  function card(r) {
    const box = el("article",undefined,"book");
    if (tab === "P3") {
      box.append(el("div",roles[r.role] || r.role,"meta"), el("h3",r.name), el("p",r.n+" 份"));
      return box;
    }
    box.style.setProperty("--tab",colors[data.subjects.indexOf(r.subject)] || "#405858");
    const meta = el("div",undefined,"meta");
    meta.append(el("span",join(r.stage,r.subject),"label"),el("span",join(sys(r),series(r))));
    box.append(meta,el("h3",r.name),el("p",r.publisher || "出版社待核"));
    if (r.personal_only) box.append(el("p","限本人学习 · 请勿外传","msg"));
    if (tab === "P0") box.append(el("p",join(r.edition,r.extra_label,r.print_confirmed && r.printing,r.blank_imprint && "印次留白",r.imprint_note && "未列印次")));
    if (tab === "gap") box.append(el("p",r.state === "review" ? "已有 "+r.candidates.length+" 份本地候选" : labels[r.state],"msg"));
    if (tab === "gap" && r.spec?.pages) box.append(el("p",join("目录 "+r.spec.pages+" 页",size(r.spec.size),delivery(r)),"subtle"));
    if (tab === "removed") box.append(el("p",r.scope),el("p","已由 "+r.replacement+" 新版替换"));
    if (["P1","P2"].includes(tab)) box.append(el("p",r.cover_note || r.reason.split(/[。；]/)[0] || r.edition,"msg"));
    const actions = el("div",undefined,"actions");
    if (tab === "P1" && r.cover_note && r.path) actions.append(link("查看正文",r.path));
    if (tab === "P0" && r.path) actions.append(link("打开 PDF",r.path));
    if (tab === "removed" && books.get(r.alternate)?.path) actions.append(link("打开新版",books.get(r.alternate).path));
    const action = {P0:"核对依据",gap:r.state === "review" ? "核对候选" : "查看书目",P1:"待核原因",P2:"旧版记录",removed:"删除依据"};
    actions.append(button(action[tab],() => detail(r),actions.firstChild ? "" : "primary"));
    if (tab === "gap" && r.reading?.url) actions.append(link("逐册入口 ↗",r.reading.url));
    else if (tab === "gap" && r.reader) actions.append(link("平台筛选 ↗",r.reader));
    if (r.pages) actions.append(el("span",r.pages+" 页","pages"));
    box.append(actions);
    return box;
  }
  function render(scroll = false) {
    const terms = $("search").value.trim().split(/\s+/).map(norm).filter(Boolean);
    const match = r => (!$("stage").value || r.stage === $("stage").value)
      && (!$("press").value || r.publisher === $("press").value)
      && (!$("state").value || r.state === $("state").value)
      && terms.every(t => textIndex.get(r).includes(t));
    const list = tab === "P3" ? rows.P3 : rows[tab].filter(match);
    const results = chosen ? list.filter(r => r.subject === chosen) : list;
    for (const b of $("subjects").children) {
      const id = b.dataset.id;
      b.lastChild.textContent = id ? list.filter(r => r.subject === id).length : list.length;
      b.setAttribute("aria-pressed",String(chosen === id));
    }
    $("heading").textContent = join(chosen || "", tabs[tab][0]);
    const unit = tab === "P0" || tab === "gap" ? " 册" : tab === "P3" ? " 组" : " 份";
    $("count").textContent = results.length + unit;
    const n = Math.ceil(results.length / perPage);
    page = Math.min(page,Math.max(0,n-1));
    $("grid").replaceChildren(...results.slice(page*perPage,(page+1)*perPage).map(card));
    if (!results.length) $("grid").append(el("div","没有匹配项。请换个关键词或重置筛选。","empty"));
    $("pages").replaceChildren();
    if (n>1) {
      const prev = button("上一页",() => {page--; render(true);});
      const next = button("下一页",() => {page++; render(true);});
      prev.disabled = !page;
      next.disabled = page+1===n;
      $("pages").append(prev,el("span",(page+1)+" / "+n),next);
    }
    if (scroll) $("heading").scrollIntoView({block:"start"});
  }
  function reset() {
    page = 0;
    chosen = "";
    for (const id of ["search","stage","press","state"]) $(id).value = "";
  }
  function select(id) {
    reset();
    tab = ["review","missing"].includes(id) ? "gap" : id;
    for (const b of $("tabs").children) b.setAttribute("aria-selected",String(b.dataset.id === tab));
    $("note").textContent = tabs[tab][1] + (tab === "removed" ? " 共释放 "+size(data.removed_size)+"。" : "");
    $("state").hidden = tab !== "gap";
    if (tab !== id) $("state").value = id;
    $("tools").hidden = $("subjects").hidden = tab === "P3";
    const presses = [...new Set(rows[tab].map(r => r.publisher).filter(Boolean))].sort((a,b) => a.localeCompare(b,"zh-CN"));
    options("press","全部出版社",presses.map(x => [x,x]));
    render();
  }
  for (const [id,[name]] of Object.entries(tabs)) {
    const b = button(id.startsWith("P") ? id+" "+name : name,() => select(id));
    b.setAttribute("role","tab");
    b.dataset.id = id;
    b.append(el("em",data.counts[id] || 0));
    $("tabs").append(b);
  }
  for (const id of ["",...data.subjects]) {
    const b = button(id || "全部学科",() => {chosen = id; page = 0; render();});
    b.dataset.id = id;
    b.append(el("span",""));
    $("subjects").append(b);
  }
  options("stage","全部学段",data.stages.map(x => [x,x]));
  options("state","全部缺口",[["review","有候选待核"],["missing","未收新版"]]);
  $("tools").oninput = () => {page = 0; render();};
  $("reset").onclick = () => {reset(); render();};
  for (const b of document.querySelectorAll("[data-go]")) b.onclick = () => {
    select(b.dataset.go);
    $("tabs").scrollIntoView({block:"nearest"});
  };
  select("P0");
})();
