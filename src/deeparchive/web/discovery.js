"use strict";
const $=id=>document.getElementById(id);
const model=JSON.parse($("payload").textContent);
const root=/\/reports\/runs\/[^/]+\/discovery\.html$/.test(location.pathname)?"../../../":"../../";
$("shelf").href=root+"shelf/index.html";
$("stamp").textContent=model.term.replace("-autumn"," 年秋季").replace("-spring"," 年春季")+"　·　更新于 "+new Date(model.stats.checked).toLocaleString("zh-CN",{hour12:false});
const labels={student:"学生书",teacher:"教参",standard:"课标",exercise:"练习",atlas:"图册",plan:"课程方案",exam:"考试资料",guidance:"指导资料",other:"其他资料",
 "NAT-01":"国家智慧教育平台","PEP-READ":"人教社","WX-SC":"文轩优教",button_pdf:"按钮已交付 PDF",chapter_bundle:"已收分章包",wrong_delivery:"交付错册",local_excerpt:"交付节选",verified_row:"已核原表",unsearched:"尚未查找",no_hit:"未命中",excluded:"相近结果已排除",reader_only:"仅书目线索",restricted:"访问受限",use_limited:"用途受限",local_candidate:"本地候选",local_review:"文件待复核",edition_review:"待核版本",located:"有文件线索",fetch_failed:"获取失败",verified:"已核验",inbox:"收件箱线索",opened_from_catalog:"从目录打开",listed_only:"仅见列表"};
const views={
 "pep-discovery-diff":["人教五组","subject","price_check","按平台标识核对独立发现与给定清单。阅读器的页码只用于复查入口。"],
 "edition-six":["原有候选","subject","target_publisher","每册都保留地区目录定位、版本冲突和下一步。文件可读性与地区实际使用版本分开核对。"],
 "new-originals":["新增原件","kind","classification","本轮新增、结构检查通过的整册文件。点击“打开本地 PDF”可离线查看。"],
 "community-focus":["五组比对","subject","repository","同学段、同学科、同社同册的文件并排列出。阅读器总页数仅用于提示差异。"],
 "community-files":["社区书库","repository","subject","可按来源和学科筛选，或搜索出版社、ISBN 和哈希。每条记录保留提交编号和原始路径。"],
 "school-focus":["文轩五组","subject","series_label","文轩优教的人教版实物，按书内封面和版权页记录出版信息。仅限本人所在学校教学。"],
 "school-files":["校内教学","publisher","result","可按出版社或实际交付结果筛选。下载按钮、独立 PDF、含分章文件的压缩包分别登记。"],
 "portal-books":["全部平台","source_id","subject","保留各平台的分组、筛选和来源地址。同册可能在多个平台重复出现。"],
 "pdf-gaps":["目标缺口","kind","result","包含已取得候选、仍需核对当季版本的目标。检索仅覆盖已登记的来源和授权本地范围。"],
 "tariff-survey":["核价普查","status","government","每个地区分开记录政府原表和出版社公示，核价信息仅供书目查找。"],
 "tariff-records":["核价明细","region","effective_state","按地区、书名或出版单位检索。申报价、自算价和核定价须按各自原表栏目解读。"],
 "edition-review":["逐份复查","baseline","classification","按哈希展示原始文件。范围外对象独立标注，未混入馆藏统计。"]
};
const heads={source_id:"全部平台",subject:"全部学科",kind:"全部类型",price_check:"核价状态",target_publisher:"出版单位",classification:"全部分类",result:"查找结果",status:"普查结果",government:"政府证据",baseline:"基线分类"};
Object.assign(heads,{publisher:"全部出版者",series_label:"教材系列",region:"全部地区",effective_state:"核读状态",repository:"全部仓库"});
const group=(x,k)=>k==="government"?(x.gov_documents?"有政府表格":"缺政府表格"):x[k];
const text=x=>Array.isArray(x)?x.map(text).join(" · "):typeof x==="boolean"?(x?"是":"否"):x&&typeof x==="object"?Object.entries(x).map(([k,v])=>k+" "+text(v)).join("　"):x==null||x===""?"待核":Object.hasOwn(labels,String(x))?labels[x]:String(x);
function make(tag,content,cls){const e=document.createElement(tag);if(cls)e.className=cls;if(content!==undefined)e.textContent=content;return e}
function valid(v){return v!==undefined&&v!==null&&v!==""&&(!Array.isArray(v)||v.length)}
const join=(...xs)=>xs.filter(valid).map(text).join(" · ");
let view="pep-discovery-diff",page=0,selected=0,rows=[],pageSize=9;
for(const [id,[name]] of Object.entries(views)){
 const n=make("button",name);
 n.append(make("i",model.tables[id].length.toLocaleString("zh-CN")));
 n.dataset.id=id;
 n.onclick=()=>choose(id);
 $("tabs").append(n)
}
function choose(id){
 view=id;
 page=selected=0;
 for(const el of $("tabs").children){el.classList.toggle("on",el.dataset.id===id);el.setAttribute("aria-pressed",el.dataset.id===id)}
 $("hint").textContent=views[id][3];$("csv").href=id+".csv";$("search").value="";
 $("search").placeholder=view==="tariff-survey"?"检索地区或发布机构":"检索书名、年级、出版者或编号";
 for(const [name,field] of [["filter",views[id][1]],["group",views[id][2]]]){
   const bucket=new Set(model.tables[id].map(x=>group(x,field)).filter(valid));
   const select=$(name);
   select.replaceChildren(new Option(heads[field],""));
   for(const v of Array.from(bucket).sort((a,b)=>text(a).localeCompare(text(b),"zh-Hans")))select.add(new Option(text(v),v));
   select.hidden=bucket.size<2
 }
 refresh()
}
const norm=s=>s.toLocaleLowerCase().normalize("NFKC").replace(/[\s·•]/g,"");
function refresh(){
 const key=$("search").value.trim().split(/\s+/).map(norm);
 const [name,a,b]=views[view];
 rows=model.tables[view].filter(x=>{
   if(($("filter").value&&group(x,a)!==$("filter").value)||($("group").value&&group(x,b)!==$("group").value))return false;
   if(!key[0])return true;
   const s=norm(Object.values(x).map(text).join(" "));
   return key.every(k=>s.includes(k))
 });
 page=selected=0; list();
}
function tag(x){
 switch(view){
  case "pep-discovery-diff":return x.price_check==="verified_row"?["原表已核","ok"]:[text(x.price_check),"gold"];
  case "edition-six":return ["待核版次","gold"];
  case "community-focus":case "community-files":return [x.readable?x.result:x.result?.includes("仅留")?"仅书目":x.result,x.readable?"ok":"gold"];
  case "school-focus":case "school-files":return [x.result,x.whole?"ok":x.chapter_count?"":"gold"];
  case "new-originals":return [x.pages+" 页","ok"];
  case "tariff-survey":return x.documents?[x.price_rows+" 行",x.gov_documents?"ok":""]:["缺原表","gold"];
  case "tariff-records":return [x.price&&/^\d+(\.\d+)?$/.test(x.price)?x.price+" 元":"待核",x.effective_state?.startsWith("待")?"gold":"ok"];
  case "edition-review":return [text(x.classification),x.active===false?"gold":""];
  default:return [text(x.result),["restricted","use_limited","fetch_failed","edition_review"].includes(x.result)?"gold":["verified","button_pdf"].includes(x.result)?"ok":""];
 }
}
function subtitle(x){
 switch(view){
  case "pep-discovery-diff":return join(x.stage,x.subject,x.viewer_available?"阅读器 1 / "+x.displayed_pages:x.reader_result?.includes("验证")?"遇到验证":"列表入口");
  case "edition-six":return join(x.target_publisher,x.codes);
  case "community-focus":case "community-files":return join(x.publisher||x.series_label,x.stage,x.pages&&x.pages+" 页",x.repository?.split("/")[0]);
  case "school-focus":case "school-files":return join(x.publisher,x.stage,x.subject,x.edition||x.series_label);
  case "new-originals":return join(x.publisher||x.source_ids,x.classification,x.use_scope?"仅本校教学":"");
  case "tariff-survey":return join(x.status,x.gov_documents?"政府原表":"");
  case "tariff-records":return join(x.region,x.publisher,x.grade,x.volume);
  case "edition-review":return join(x.baseline,x.pages+" 页",x.source_ids);
  default:return join(x.source_id,x.stage,x.subject,x.publisher,x.codes);
 }
}
function list(){
 $("results").replaceChildren();
 $("count").textContent=views[view][0]+"　"+rows.length.toLocaleString("zh-CN")+" 项";
 $("prev").disabled=page===0;$("next").disabled=(page+1)*pageSize>=rows.length;
 $("page").textContent=rows.length?(page+1)+" / "+Math.ceil(rows.length/pageSize):"无结果";
 if(!rows.length)$("results").append(make("p","没有匹配的记录。可更换关键词或重置筛选。","empty"));
 rows.slice(page*pageSize,(page+1)*pageSize).forEach((x,i)=>{
    const b=make("button",undefined,"entry");
    const l=make("span");
    l.append(make("strong",x.title||x.sha256||"题名待核"),make("small",subtitle(x)));
    const [v,cls]=tag(x);
    b.append(l,make("span",v,"pill "+cls));b.onclick=()=>{
      selected=page*pageSize+i;detail();
      if(matchMedia("(max-width:770px)").matches){$("detail").focus({preventScroll:true});$("detail").scrollIntoView({block:"start"})}
    };
    $("results").append(b)
 });
 detail()
}
function detail(){
 const d=$("detail"),x=rows[selected];
 d.replaceChildren();d.scrollTop=0;
 Array.from($("results").children).forEach((b,i)=>{
   const on=i===selected-page*pageSize;b.classList.toggle("on",on);b.setAttribute("aria-pressed",on)
 });
 if(!x){d.append(make("div","选择一项查阅对应的证据。","sub"));return}
 const r=make("div",undefined,"row"),[v,cls]=tag(x);
 r.append(make("span",v,"pill "+cls),make("span",(selected+1)+" / "+rows.length,"sub"));
 d.append(r,make("h2",x.title||"题名待核"),make("p",subtitle(x),"sub"));
 function facts(title,pairs){
    const dl=make("dl",undefined,"facts");
    for(const [n,val] of pairs){
       if(!valid(val))continue;
       dl.append(make("dt",n),make("dd",text(val),["SHA-256","平台编号","目标 ID","ISBN"].includes(n)?"mono":""))
    }
    if(dl.children.length){if(title)d.append(make("h3",title));d.append(dl)}
 }
 function links(actions){
   const div=make("div",undefined,"actions");
   for(const [title,url,local] of actions){
     if(!url)continue;
     if(!local&&!/^https?:\/\//i.test(url))continue;
     const a=make("a",title,local?"local":"");
     a.target="_blank";a.rel="noopener noreferrer";a.href=url;div.append(a)
   }
   if(div.children.length)d.append(div)
 }
 function pdf(h,p){
   if(!h||!/^[0-9a-f]{64}$/.test(h))return null;
   return root+"objects/sha256/"+h.slice(0,2)+"/"+h.slice(2,4)+"/"+h+".pdf"+(p&&/^\d+$/.test(p)?"#page="+p:"")
 }
 if(x.use_scope){
    d.append(make("div",x.use_scope,"cue"));
    links([["查看使用条款 ↗",x.rights]])
 }
 if(view.startsWith("community-")){
    links([["本地 PDF ↗",x.readable?pdf(x.sha256):null,true],["社区原始记录 ↗",x.source_ref],["出版社阅读入口 ↗",x.reader_url]]);
    facts("社区来源",[["仓库",x.repository],["提交",x.commit],["原路径",x.git_path],["文件组成",x.part_count>1?x.part_count+" 个分片":"单文件"],["目录标签",x.series_label],["上游标注",x.upstream_claim],["第三方版本说明",x.upstream_status],["核对结果",x.comparison],["目录页数",x.expected_pages],["阅读器页数",x.displayed_pages],["失败原因",x.error],["复查",x.next_check]]);
    if(x.pages_agree===false)d.append(make("p","在线页数和文件页数有差异，须复查版本与页序。","cue"))
 }
 if(view.startsWith("school-")){
    facts("目录与交付",[["目录题名",x.source_title],["出版者",x.publisher],["目录页次",x.page],["标示大小",x.size],["结果",x.result],["异常",x.error],["复查",x.next_check]]);
    links([["打开来源目录 ↗",x.source_ref],["阅读入口 ↗",x.reader_url]])
 }
 if(x.sha256){
    if(!view.startsWith("community-"))links([["打开本地 PDF ↗",x.readable?pdf(x.sha256):null,true],["查看来源 ↗",x.urls]]);
    facts("原件与版次",[["目录题名",!view.startsWith("school-")&&x.source_title!==x.title?x.source_title:null],["封面",x.cover],["版权页",x.copyright],["ISBN",x.isbn],["版次",x.edition],["印次",x.printing],["课标",x.standard],["年份线索",x.revision],["抽查页",x.pages_checked],["文件页数",x.pages],["SHA-256",x.sha256]]);
    facts("版本判断",[["地区证据",x.regional_basis],["目录定位",x.refs],["冲突或缺失",x.conflict],["结论",x.conclusion],["下一步",x.action]])
 }else if(view.startsWith("school-")){
    facts("压缩包",[["文件数",x.chapter_count||null],["SHA-256",x.bundle_sha256]]);
    for(const u of x.units||[]){
       d.append(make("p",join(u.title,u.pages&&u.pages+" 页","包内原序 "+u.part),"cue"));
       links([["打开分章 PDF ↗",u.readable?pdf(u.hash):null,true]])
    }
 }else if(view==="pep-discovery-diff"){
    const seen=new Set();
    for(const b of x.community_files||[]){
       if(seen.has(b.sha256))continue;
       seen.add(b.sha256);
       d.append(make("div",join(b.repository,b.comparison,b.use_scope),"cue"));
       facts("社区文件",[["题名",b.title],["ISBN",b.isbn],["课标",b.standard],["版次",b.edition],["文件页数",b.pages],["在线页数一致",b.pages_agree],["差异",b.conflict]]);
       links([["打开本地 PDF ↗",pdf(b.sha256),true],["查看社区来源 ↗",b.source_ref]])
    }
    for(const b of x.same_title_files||[]){
       d.append(make("div",join("另源同名同册",b.conclusion,b.use_scope),"cue"));
       facts("书内证据",[["目录题名",b.source_title],["书内题名",b.title],["课标",b.standard],["ISBN",b.isbn],["版印次",join(b.edition,b.printing)],["页数",b.pages],["差异",b.conflict]]);
       links([["打开校内教学 PDF ↗",pdf(b.sha256),true]])
    }
    facts("入口复查",[["发现状态",x.result],["平台编号",x.platform_id],["目录页码",x.catalog_page],["本机点击",x.reader_result],["清单记录",join(x.seed_observation,x.seed_pages&&x.seed_pages+" 页")],["人教社独立 PDF",x.pdf_available?"已核到位":"尚未核得"],["国家平台",x.smartedu_title],["可见筛选",x.smartedu_selection],["平台标注的课标年",x.smartedu_standard],["国家平台单册",x.smartedu_reader]]);
    links([["出版社目录 ↗",x.source_ref],["国家平台 ↗",x.smartedu_filter],["阅读地址 ↗",x.reader_url]]);
    facts("核价证据",[["原表状态",x.price_check],["定位",x.price_page&&("第 "+x.price_page+" 页 · 序号 "+x.price_row)],["含税或零售价",x.price_checked&&x.price_checked+" 元"],["原文自动匹配",x.price_row?x.automatic_price_match:null]]);
    links([["打开本地核价表 ↗",pdf(x.price_hash,x.price_page),true],["政府原表 ↗",x.price_source]]);
    facts("其他地区核价",[["同社同册",x.other_prices]]);
    d.append(make("div","建议从出版社目录点入书目。直接打开阅读地址可能触发验证。核价只证明该行在列。","cue"))
 }else if(view==="tariff-records"){
    facts("表内价格与用途",[["价格栏目",x.price_field],["价格原值",x.price],["核读状态",x.effective_state],["出版者",x.publisher],["年级册次",join(x.grade,x.volume)],["地区",x.region],["发布单位",x.agency],["来源类别",x.level==="publisher"?"出版社公示":"部门文件或正式转载"]]);
    facts("核价出处",[["文件",x.document],["分表",x.sheet],["定位",x.locator],["表内序号",x.serial||"原表未标明"],["合用价格的附行",x.detail_lines||null],["核读人",x.readback_by],["核读依据",x.readback_basis],["原解析",x.raw],["SHA-256",x.hash]]);
    const f=pdf(x.hash), ext=x.format;
    const local=f&&["pdf","jpg","png","xlsx","xls"].includes(ext)?(ext==="pdf"?pdf(x.hash,x.page):f.replace(/\.pdf$/,"."+ext)):null;
    links([["打开本地原表 ↗",local,true],["查看原始来源 ↗",x.source_ref]]);
    d.append(make("div","核价、选用和版次分别查证。序号及识别码不作 ISBN。","cue"));
 }else if(view==="tariff-survey"){
    facts("证据范围",[["资料状态",x.status],["政府文件",x.gov_documents],["出版社公示",x.publisher_documents],["定位行数",x.price_rows],["已查机构",x.agencies],["查询数",x.queries]]);
    for(const s of x.sources||[]){
       d.append(make("p",join(s.title,s.rows+" 行"),"cue"));
       const f=model.tables["edition-review"].find(e=>e.sha256===s.hash&&e.readable);
       if(f)links([["打开本地核价表 ↗",pdf(s.hash),true]]);
       if(["jpg","png"].includes(s.image)&&pdf(s.hash))links([["查看本地公示原图 ↗",pdf(s.hash).replace(/\.pdf$/,"."+s.image),true]])
    }
    facts("后续",[["已查",x.checked],["复查",x.next_check]])
 }else {
    facts("书目依据",[["平台",x.source_id],["学制",x.system],["出版者",x.publisher],["册别",join(x.grade,x.module||x.volume)],["来源类型",x.origin],["选中条件",x.selected],["页次",x.page],["相关地区",x.regions],["地区码",x.codes],["固定学生书",x.fixed_student],["目录关联",x.confirmed_scope],["阅读线索",x.reader_ids],["下载控件",x.download_control],["标示大小",x.displayed_size],["阅读已打开",x.viewer_available?"是":view==="portal-books"?"待核":null],["独立 PDF",x.pdf_available?"已核得":x.original_pdf?"本地候选":"未核得"]]);
    facts("交付核对",[["交付结果",x.delivery],["对应书名",x.printed_title],["独立分章",x.chapter_count||null]]);
    links([["打开本地 PDF ↗",pdf(x.delivered_hash),true],["打开来源目录 ↗",x.source_ref],["阅读入口 ↗",x.reader_url]]);
    facts("查找记录",[["结果",x.reason],["排除原因",x.excluded],["下一步",x.action],["检查日期",x.checked],["复查日期",x.next_check],["目标 ID",x.target_id]])
 }
 if(x.leads?.length){
    d.append(make("h3","原件查找线索"));
    for(const h of x.leads){
       if(h.use_scope&&x.same_title_files?.some(b=>b.sha256===h.hash))continue;
       d.append(make("p",join(h.agency||h.source,h.printed_title||h.title,h.access_error||h.reason||h.conclusion||h.by,h.use_scope),"cue"));
       links([["查看来源页 ↗",h.page],["查看本地候选 ↗",h.original_pdf?pdf(h.hash):null,true]]);
       if(h.next_check)facts("",[["复查日期",h.next_check]])
    }
 }
 if(x.similar_products?.length){
    for(const h of x.similar_products){
       facts("相近产品，书号未沿用",[["产品书名",h.title],["ISBN",h.isbn],["出版时间",h.edition],["丛书",h.series],["判别",h.reason]]);
       links([["查看产品说明 ↗",h.url]])
    }
 }
 if(matchMedia("(max-width:770px)").matches){
    const back=make("button","返回列表");back.onclick=()=>$("browse").scrollIntoView();d.append(back)
 }
}
$("search").oninput=refresh;$("filter").onchange=refresh;$("group").onchange=refresh;
$("prev").onclick=()=>{page--;selected=page*pageSize;list()};
$("next").onclick=()=>{page++;selected=page*pageSize;list()};
$("reset").onclick=()=>choose(view);
choose("pep-discovery-diff");
