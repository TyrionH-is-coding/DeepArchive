"use strict";
const $=id=>document.getElementById(id);
const mode=document.body.dataset.mode, prefix=document.body.dataset.prefix, live=mode==="live";
const fmt=n=>Number(n||0).toLocaleString("zh-CN");
const size=n=>n>1073741824?(n/1073741824).toFixed(2)+" GiB":n>1048576?(n/1048576).toFixed(1)+" MiB":Math.ceil(n/1024)+" KiB";
const date=x=>x?new Date(x).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}):"未记录";
const clean=s=>(s||"").normalize("NFKC").toLowerCase().replace(/[\s—－-]/g,"");
const join=(...xs)=>xs.filter(Boolean).join(" · ");
const uniq=values=>[...new Set(values.filter(Boolean))];
const role={full:"整册候选",part:"分卷",companion:"配套资料",entry:"出版入口",sample:"样章",chapter:"章节",excerpt:"疑似节选",catalog:"目录",errata:"勘误"};
const companion={paired:"教参已核实",known:"有配套，待补",none:"无独立教参",unknown:"配套未知"};
const state={partial:"部分完成",paused:"已暂停",done:"已完成",running:"进行中",failed:"失败",interrupted:"中断",offline:"离线核对",saved:"已保存",reused:"已复用",gone:"链接失效",restricted:"受限",quarantine:"已隔离",new:"待查",blocked:"受阻",complete:"已核完整",open:"待复核",deferred:"已暂缓",passed:"已通过",pending:"待核",review:"待复核",confirmed:"已确认",candidate:"待确认",unmatched:"未配对",rejected:"已否决"};
const category={audit:"抽查",identity:"版本核实",conflict:"版本冲突",sample:"批次异常",pages:"页码异常",excerpt:"疑似节选",integrity:"完整性",catalog:"目录不完整",catalog_row:"目录行",ocr_table:"扫描表",classification:"分类",import:"导入",format:"格式",unmatched:"未配对",restricted:"受限入口",source:"来源问题",index:"入口变化",processing:"处理错误",revision:"内容更新",policy:"范围外入口",backup:"备份"};
const term=t=>(t||"").replace("-autumn"," 秋").replace("-spring"," 春").replace("unknown","学期待核").replace("historical","历史版本");
const keyList={term:"学期",region:"地区",stage:"学段",grade:"年级",subject:"学科",publisher:"出版社",system:"学制",variant:"版本",edition:"版次",volume:"册次",kind:"资料类型",status:"保存状态",scope:"适用范围"};
const scopeNames={publisher_listing:"出版线索",national_course:"国家课程",supplement:"配套与教辅",unassigned:"未配书目",sports_school:"体育运动学校",special:"特殊教育",local_course:"地方课程",minority:"民族语言",standard:"课程文件"};
const values={verified:"已核验 PDF",review:"本地待核",missing:"尚无入口",restricted:"受限",located:"只有入口",excerpt:"样章与节选",unverified:"未核验整册",incomplete:"缺分卷",counted:"已确认应收"};
let D=JSON.parse($("data").textContent),active=mode==="shelf"?"books":"overview",points,byID,chosen="",page=0,reviewPage=0,reviewSet=[],found=[],tickBusy=false;
const el=(tag,cls="",...children)=>{const e=document.createElement(tag);if(cls)e.className=cls;for(const x of children)if(x!=null)e.append(x);return e};
const txt=(text,cls="")=>el("span",cls,String(text??"—"));
const btn=(text,action,cls="")=>{const b=el("button",cls,text);b.type="button";b.onclick=action;return b};
function a(name,href,cls=""){const e=el("a",cls,name);e.href=href;e.rel="noreferrer noopener";e.target="_blank";return e}
function external(label,url){return /^https?:\/\//i.test(url||"")?a(label,url):txt("未登记直链","quiet")}
function badge(label,style){return txt(label,"badge "+(style||""))}
function dl(fields){const out=el("dl");for(const [k,v] of Object.entries(fields))if(v!==null&&v!==undefined&&v!=="")out.append(el("dt","",k),el("dd","",v instanceof Node?v:String(v)));return out}
function table(head,rows){
 if(!rows.length)return el("div","empty","当前条件下没有记录");
 const body=el("tbody");
 for(const row of rows)body.append(el("tr","",...row.map(x=>el("td","",x instanceof Node?x:String(x??"—")))));
 return el("div","scroll",el("table","",el("thead","",el("tr","",...head.map(h=>el("th","",h)))),body))
}
function option(select,id,label){const o=el("option","",label);o.value=id;select.append(o)}
function stat(title,n,detail,action){const b=btn(title,action,"stat");b.append(el("strong","",n),el("small","",detail));return b}
function showMessage(text){$("toast").textContent=text;$("toast").hidden=false;clearTimeout(showMessage.t);showMessage.t=setTimeout(()=>$("toast").hidden=true,4500)}
function go(tab){
 if(!$(tab))return;active=tab;
 for(const id of ["overview","books","survey","reviews","events"])$(id).hidden=id!==tab;
 for(const b of document.querySelectorAll("[data-tab]")){b.classList.toggle("on",b.dataset.tab===tab);b.setAttribute("aria-pressed",String(b.dataset.tab===tab))}
 if(tab==="reviews")renderReviews();
 if(tab==="survey")renderScope();
 if(tab==="events")timeline();
 if(tab==="overview")overview();
 if(tab==="books")renderBooks(false);
 window.scrollTo({top:0,behavior:"instant"})
}
function start(){
 const old=Object.fromEntries(Object.keys(keyList).map(k=>[k,$("f_"+k)?.value]));
 byID=new Map(D.items.map(x=>[x.id,x]));points=new Map((D.reviews||[]).map(x=>[x.id,x]));
 $("demo").hidden=!D.demo;
 $("alertCount")&&($("alertCount").textContent=fmt(D.status.review));
 $("foot").textContent=term(D.status.term)+" · "+date(D.status.as_of);
 $("bookCounter").textContent=fmt(D.status.library.pdf)+" 份本地 PDF · "+fmt(D.items.length)+" 条书目与文件记录";
 $("filters").replaceChildren();
 for(const [k,title] of Object.entries(keyList)){
  const box=el("select");box.id="f_"+k;box.setAttribute("aria-label",title);option(box,"","全部"+title);
  let vals=k==="status"?Object.keys(values):uniq(D.items.flatMap(r=>k==="term"||k==="region"?r.refs.map(t=>t[k]):[r[k]]));
  if(k!=="status")vals.sort((a,b)=>String(a).localeCompare(String(b),"zh-CN",{numeric:true}));
  for(const val of vals)option(box,val,k==="term"?term(val):k==="kind"?D.labels[val]||val:k==="status"?values[val]:k==="scope"?scopeNames[val]||val:val);
  if(k==="kind")option(box,"rest","其他 PDF");
  box.value=old[k]||"";box.onchange=()=>{if(k==="kind")chosen=box.value;renderBooks()};$("filters").append(box)
 }
 if(D.reviews){const type=$("reviewKind"),was=type.value;type.replaceChildren();option(type,"","全部异常类型");for(const k of uniq(D.reviews.map(r=>r.category)))option(type,k,category[k]||k);type.value=was}
 go(active)
}
function choose(k,status="",extra={}){
 $("q").value="";$("hasPdf").checked=false;chosen=k;
 for(const key of Object.keys(keyList))$("f_"+key).value=key==="kind"?k:key==="status"?status:extra[key]||"";
 page=0;go("books")
}
function bits(row){
 if(row.verified_pdf)return ["已核验 PDF","good"];
 if(row.check==="failed")return ["文件异常","bad"];
 if((row.files||[]).some(f=>["sample","chapter","excerpt"].includes(f.role)))return ["章节或节选","alert"];
 if(row.access==="local"&&row.missing_parts?.length)return ["缺分卷","alert"];
 if(row.access==="local")return [row.has_pdf?"本地待核":"其他格式","alert"];
 if(row.access==="restricted")return ["受限入口","alert"];
 if(row.access==="located")return ["仅有入口",""];
 return [row.pending?"书目待核":"待补原件",""]
}
function selected(r,f){
 for(const [k,v] of Object.entries(f)){
  if(k==="term"||k==="region"||!v)continue;
  if(k==="status"){
   if(v==="verified"&&!r.verified_pdf||v==="unverified"&&r.verified_pdf||v==="review"&&r.check!=="review"||v==="excerpt"&&!r.files.some(x=>["chapter","excerpt","sample"].includes(x.role))||v==="incomplete"&&!(r.total>1&&r.missing_parts?.length)||v==="counted"&&!r.refs.some(e=>e.counted&&(!f.term||e.term===f.term)&&(!f.region||e.region===f.region))||["restricted","located","missing"].includes(v)&&r.access!==v)return false
  }else if(k==="kind"&&v==="rest"){if(!r.files.some(x=>x.other_pdf&&x.match!=="rejected"))return false}
  else if(String(r[k])!==v)return false
 }
 return (!f.term&&!f.region)||r.refs.some(x=>(!f.term||f.term===x.term)&&(!f.region||f.region===x.region))
}
function pages(root,n,p,action,total=25){
 const count=Math.ceil(n/total);
 if(count<=1){root.replaceChildren();root.hidden=true;return}
 root.hidden=false;
 const prev=btn("上一页",()=>action(p-1)),next=btn("下一页",()=>action(p+1));prev.disabled=p<1;next.disabled=p>=count-1;
 const jump=el("input");jump.type="number";jump.min=1;jump.max=count;jump.value=p+1;jump.style.width="82px";jump.setAttribute("aria-label","页码");
 jump.onchange=()=>action(Math.max(0,Math.min(count-1,Number(jump.value||1)-1)));
 root.replaceChildren(txt(fmt(p*total+1)+" – "+fmt(Math.min(n,(p+1)*total))+" / "+fmt(n)),el("div","actions",prev,jump,txt("/ "+fmt(count)),next))
}
function fileLink(f,name="打开 PDF"){
 const url=live?"/admin/pdf/"+encodeURIComponent(f.id):prefix+f.path;
 return a(name,url,"btn primary")
}
function showScope(counted,filters){
 const stats=$("scopeStats");
 stats.ontoggle=()=>{if(stats.open)showScope(counted,filters)};
 if(!stats.open)return;
 const group=new Map();
 for(const row of counted){
  if(!group.has(row.kind))group.set(row.kind,[]);
  group.get(row.kind).push(row);
 }
 const numbers=(name,rows)=>{
  const n=rows.length;
  return [name,fmt(n),...["located","arrived","original_pdf","verified","verified_pdf"].map(k=>{
   const got=rows.filter(r=>r[k]).length;
   return n?fmt(got)+" · "+(got/n*100).toFixed(1)+"%":"不适用"
  })]
 };
 const students=group.get("student")||[];
 const known=students.filter(r=>["known","paired"].includes(r.companion)).length;
 const paired=students.filter(r=>r.companion==="paired").length;
 $("scopeData").replaceChildren(
  el("p","quiet",join(filters.term?term(filters.term):"跨学期去重",filters.region||"全部地区","分母为下列结果中有明确选用证据的书目，包含当前保存状态筛选。")),
  table(["资料类型","已确认应收","已定位","全卷到位","原始 PDF","已核验","已验 PDF"],
    [numbers("合计",counted),...[...group].map(([k,v])=>numbers(D.labels[k]||k,v))]),
  el("p","quiet",join("已核实配套教参 "+(known?paired+" / "+known:"不适用"),"配套未知 "+students.filter(r=>r.companion==="unknown").length,"无独立教参 "+students.filter(r=>r.companion==="none").length,"本表仅描述已知资料")))
}
function renderBooks(reset=true){
 if(reset)page=0;
 const q=$("q").value.trim().split(/\s+/).map(clean),has=$("hasPdf").checked;
 const filters={};
 for(const k of Object.keys(keyList)){const b=$("f_"+k);filters[k]=b.value;b.classList.toggle("picked",!!b.value)}
 if(chosen==="rest")filters.kind="rest";else chosen=filters.kind;
 const lib=D.status.library;
 const cards=[["","全部资料",lib.pdf,"去重后的可读 PDF"],["student","学生教材",lib.student,"已核验整册"],["teacher","教师用书",lib.teacher,"已核验教参"],["standard","课程标准",lib.standard,"已核验文件"],["rest","其他 PDF",lib.other_pdf,"含目录、方案、待核及节选"]];
 $("types").replaceChildren(...cards.map(([k,t,n,note])=>{
  const stateFilter=k&&k!=="rest"?"verified":"";
  const b=stat(t,fmt(n),note,()=>{chosen=k;$("f_kind").value=k;$("f_status").value=stateFilter;renderBooks()});
  const on=k===chosen&&(!k||filters.status===stateFilter);
  b.classList.toggle("on",on);b.setAttribute("aria-pressed",String(on));return b
 }));
 found=D.items.filter(r=>(!has||r.has_pdf)&&selected(r,filters)&&q.every(w=>clean(r.keywords).includes(w)));
 const order=$("order").value;
 const rank=x=>x.verified_pdf?({student:0,teacher:1,standard:2}[x.kind]??3):x.has_pdf?4:x.access==="local"?5:x.access==="located"?6:x.pending?8:7;
 const stamp=r=>r.files[0]?.date||"";
 const collator=new Intl.Collator("zh-CN",{numeric:true});
 found.sort((a,b)=>(order==="home"?rank(a)-rank(b):order==="date"?stamp(b).localeCompare(stamp(a)):0)||collator.compare(a.title,b.title)||a.id.localeCompare(b.id));
 if(page*25>=found.length)page=0;
 const counted=found.filter(r=>r.refs.some(t=>t.counted&&(!filters.term||filters.term===t.term)&&(!filters.region||filters.region===t.region)));
 const hashes=new Set();
 for(const r of found)for(const f of r.files)if(f.path&&f.match!=="rejected"&&(chosen!=="rest"||f.other_pdf))hashes.add(f.hash);
 $("found").textContent=join("匹配 "+fmt(found.length)+" 条","去重 PDF "+fmt(hashes.size)+" 份","已确认应收 "+fmt(counted.length)+" 条");
 showScope(counted,filters);
 const rows=found.slice(page*25,page*25+25).map(r=>{
  const files=r.files.filter(f=>f.path&&f.match!=="rejected"),file=files[0];
  const icon=txt(({student:"学",teacher:"教",standard:"标",catalog:"目"})[r.kind]||"档","spine "+(r.kind||"other"));
  const title=el("div","bookline",icon,el("div","",btn(r.title,()=>item(r.id),"booktitle"),txt(join(D.labels[r.kind],r.stage,r.system,r.grade,r.volume||r.module,r.use_scope&&"仅本校教学"),"meta")));
  const edition=el("div","",r.publisher||r.refs[0]?.source||"出版者待核",txt(join(r.edition||r.revision_year&&r.revision_year+"年修订"||r.standard_year&&r.standard_year+"年版"||"版次待核",r.series,r.variant!=="普通"&&r.variant),"meta"));
  const saved=el("div","",badge(...bits(r)),txt(r.sections?.length?r.sections.map(x=>"单元 "+x.saved+"/"+x.total).join(" · "):file?join(file.pages+" 页",file.hash.slice(0,8)):r.pending||"—","meta"));
  const details=el("div","",r.kind==="student"?companion[r.companion]:"—",txt(file?join(file.date,r.missing_parts?.length&&r.total>1&&"缺卷 "+r.missing_parts.join("、")):uniq(r.refs.map(t=>term(t.term))).slice(0,2).join(" / "),"meta"));
  const ops=el("div","actions",files.length===1?fileLink(file):null,btn(r.sections?.length?"选择单元":files.length>1?"选分卷 / 版本":"详情",()=>item(r.id),"sub"));
  return [title,edition,saved,details,ops]
 });
 $("results").replaceChildren(rows.length?table(["书名与册次","出版与版本","核验状态","配套与保存日","本地查阅"],rows):el("div","empty","未找到符合条件的版本。请调整关键词或筛选范围。"));
 pages($("pager"),found.length,page,p=>{page=p;renderBooks(false);$("found").scrollIntoView({block:"start"})})
}
function panel(...nodes){$("drawerBody").replaceChildren(...nodes);if(!$("drawer").open)$("drawer").showModal();$("drawer").scrollTop=0}
function item(id){
 const r=byID.get(id);if(!r){showMessage("该资料不在当前快照");return}
 const parts=[el("h2","",r.title),badge(...bits(r)),dl({"使用范围":r.use_scope,"资料 ID":id,"资料类型":D.labels[r.kind],"年级及册次":join(r.stage,r.system,r.grade,r.volume,r.module),"版本":join(r.publisher,r.series,r.edition||"版次待核",r.printing,r.variant),"ISBN":r.isbn||"未确认","课标与修订":join(r.standard_year,r.revision_year),"适用范围":scopeNames[r.scope]||r.scope,"教师配套":r.kind==="student"?companion[r.companion]:null,"其他介质":r.medium&&r.medium+"，独立核查","缺卷":r.total>1&&r.missing_parts?.length?r.missing_parts.join("、"):null,"单元目录":r.sections?.map(x=>x.saved+"/"+x.total+(x.missing.length?"，缺第 "+x.missing.join("、")+" 项":"，可见单元均已保存")+"。章节不计整册").join(" · "),"目录疑点":r.pending})];
 parts.push(el("h3","","保存与版本依据"));
 if(!r.files.length)parts.push(el("p","quiet","未取得本地原件，不能用相近版本替代。"));
 for(const f of r.files){
  const buttons=el("div","actions");
  if(f.path){buttons.append(fileLink(f));if(!live)buttons.append(a("打开所在目录",prefix+f.path.slice(0,f.path.lastIndexOf("/")+1),"btn"));else buttons.append(btn("在资源管理器中定位",()=>admin({action:"locate",id:f.id})))}
  if(f.rights)buttons.append(external("使用条款 ↗",f.rights));if(f.source)buttons.append(external("来源 ↗",f.source));
  parts.push(el("div","evidence",el("strong","",join(f.source_id,f.role==="full"&&r.verified_pdf?"正文":role[f.role],f.total>1&&(f.role==="chapter"?(f.parent?"包内原序 ":"单元顺序 "):"卷 ")+f.part+"/"+f.total,f.role==="chapter"&&f.name,f.style==="scan"?"扫描件":f.style==="text"?"文字版":null)),dl({"使用范围":f.use_scope,"文件 ID":f.id,"保存":join(f.date,f.pages&&f.pages+" 页",f.bytes&&size(f.bytes)),"状态":join(state[f.technical],state[f.match],f.integrity),"核对依据":f.basis,"异常":f.error,"压缩包成员":f.member,"SHA-256":f.hash}),buttons))
 }
 if(r.relations){parts.push(el("h3","","配套和版本关系"));for(const rel of r.relations)parts.push(el("p","evidence",btn(rel.title,()=>item(rel.other),"booktitle"),txt(join(state[rel.state],rel.evidence),"meta")))}
 if(r.tried){parts.push(el("h3","","已查线索"));for(const j of r.tried)parts.push(dl({"核查时间":j.date,"查找范围":j.scope,"各轮范围":j.sources.map((x,i)=>"第 "+(i+1)+" 轮 "+x+" 个登记来源").join("，"),"结果":j.error||"已核查","相关线索":j.examples.join(" / "),"下次复查":j.next}))}
 parts.push(el("h3","","来源与选用证据"));
 for(const e of r.refs)parts.push(el("div","evidence",txt(join(term(e.term),e.region,e.source,e.code,e.locator)),txt(e.counted?"列入对应学期应收清单":"出版或使用线索，未计入应收","meta"),e.url?external("查看来源 ↗",e.url):null));
 if(r.issues&&D.reviews){for(const rid of r.issues)if(points.has(rid))parts.push(btn(points.get(rid).reason,()=>reviewDetail(rid)))}
 panel(...parts)
}

function overview(){
 const s=D.status,l=s.library,c=s.coverage;
 $("asOf").textContent=term(s.term)+"  /  "+date(s.as_of);
 $("summaryActions").replaceChildren(badge(state[s.run.state]||"尚未开始",s.run.state==="done"?"good":"alert"),live?btn("查阅书架",()=>choose(""),"primary"):a("打开离线书架 ↗",prefix+"shelf/index.html","btn primary"));
 $("metrics").replaceChildren(stat("可读 PDF",fmt(l.pdf),"其中今日新增 "+fmt(s.new_today),()=>{$("hasPdf").checked=true;go("books")}),
 ...["student","teacher","standard"].map(k=>stat(D.labels[k],fmt(l[k]),"已核验原始 PDF",()=>choose(k,"verified"))),
 stat("其他 PDF",fmt(l.other_pdf),"含方案、目录、待核及节选",()=>choose("rest")));
 const grid=arr=>el("div","grid",...arr.map(([label,n])=>el("div","",txt(label,"quiet"),el("strong","",n))));
 $("totals").replaceChildren(grid([["本轮复用",fmt(s.run_files.reused)],["已核验整册",fmt(l.student+l.teacher)],["目录 PDF",fmt(new Set(D.items.filter(r=>r.kind==="catalog").flatMap(r=>r.files.filter(f=>f.path).map(f=>f.hash))).size)],["缺卷",fmt(c.partial_volumes)],["仅有入口",fmt(c.located-c.arrived-c.partial_volumes)],["隔离记录",fmt(s.quarantine)],["在审",fmt(s.review)],["馆藏占用",size(l.bytes)],["磁盘可用",size(s.disk.free)]]),
 el("div","mark "+(c.national_rate===null?"warn":""),"全国覆盖率　"+(c.national_rate==null?c.confidence:(c.national_rate*100).toFixed(1)+"%")+"　·　"+term(s.term)+" 仅统计具备选用依据的书目。出版信息与历史文件另计。"));
 $("coverage").replaceChildren(table(["类型","应收","已定位","全卷到位","已验 PDF"],Object.entries(c.by_kind).filter(([k,n])=>n.denominator||["student","teacher","standard"].includes(k)).map(([k,n])=>[btn(D.labels[k]||k,()=>choose(k,"counted",{term:s.term}),"sub"),fmt(n.denominator),fmt(n.located),fmt(n.arrived),fmt(n.verified_pdf)])),el("p","quiet","配套教参 "+c.companion.verified+" / "+c.companion.known+"　·　配套未知 "+c.companion.unknown+"　·　无独立出版物 "+c.companion.exempt),el("p","quiet","同一出版物有多条选用证据时只计一次。已核验文件若无独立页数参考，只说明未发现阻断异常。"));
 $("activity").replaceChildren(dl({"采集周期":s.run.id,"当前待执行":fmt(s.due),"本轮新存":fmt(s.run_files.saved),"本轮失败":fmt(s.run_files.failed),"本轮受限":fmt(s.run_files.restricted),"来源成功记录":fmt(s.sources.success)+" / "+fmt(s.sources.registered),"受限来源":fmt(s.sources.restricted),"地区与学段":fmt(c.catalogs.attempted)+" / "+fmt(c.catalogs.planned)+" 项已查","缺口":fmt(c.unresolved.length)+" 项未确认附件","已核完整目录":fmt(c.catalogs.complete)+"　部分目录 "+fmt(c.catalogs.partial),"目录待核行":fmt(c.catalogs.pending)}),el("div","actions",btn("打开普查明细",()=>go("survey")),btn("前往复核台",()=>go("reviews"))));
 $("first").replaceChildren(table(["入口","发现","已请求","曾新存","曾复用","本地","失败","未执行"],Object.entries(s.initial).map(([id,r])=>[id,...["candidates","requested","saved","reused","local","failed","unattempted"].map(k=>r[k])])),el("p","quiet","按来源和原始下载地址去重。新存和复用为历史动作，可能指向同一文件。"));
 $("protection").replaceChildren(dl({"可读 PDF":size(l.pdf_bytes),"全部对象":fmt(l.all_objects)+" 个 · "+size(l.all_bytes),"范围外保留":fmt(l.excluded)+" 个，不进入书架与教材统计","空间保留线":size(s.disk.floor),"最近备份":s.backup?date(s.backup.at)+(s.backup.kind==="index"?" · 仅索引":" · 含原件"):"尚未备份","无第二份副本":fmt(l.unprotected_pdf)+" 份 PDF，全部对象中 "+fmt(l.unprotected_objects)+" 个"}),el("p","mark "+(l.unprotected_objects?"warn":""),l.unprotected_objects?"仅本机一份，硬盘损坏可能丢失。GitHub 和索引快照都不含教材原件。":"已有原件副本。请另外核对两个位置是否位于独立物理盘。"));
 if(!live)$("protection").append(el("div","actions",...["targets.csv","missing.csv","catalogs.csv","survey.csv","sources.csv","publishers.csv",D.compressed_inventory?"inventory.jsonl.gz":"inventory.jsonl","review.csv","pdf-tasks.csv","coverage.json","acceptance.json"].map(k=>a(k,k,"sub"))))
}
let scopeActive="地区与学段";
function renderScope(tab=scopeActive){
 scopeActive=tab;
 $("scopeTabs").replaceChildren(...["地区与学段","目录版本","出版单位","来源访问"].map(k=>btn(k,()=>renderScope(k),k===tab?"on":"")));
 let headers=[],rows=[],note="";
 if(tab==="地区与学段"){headers=["地区","学段","公开入口核对结果","检查时间","下次复查","来源"];rows=D.surveys.map(r=>[r.region,r.stage,badge(r.outcome,r.outcome==="已确认附件"?"good":"alert"),date(r.checked),date(r.next_check),external("官方入口 ↗",r.entry)]);note="状态限于实际核查过的入口。地方自编表、学校征订单、出版社价格表各有适用范围。"}
 if(tab==="目录版本"){headers=["学期","来源","范围","状态","已解析","待核","已排除","问题"];rows=D.catalogs.map(x=>[term(x.term),x.source_id,x.scope,state[x.state]||x.state,x.parsed,x.pending,x.excluded,x.issue]);note="保留历史快照，跨页条目按逻辑行登记。不同目录的行数不可直接相加作为分母。"}
 if(tab==="出版单位"){headers=["出版单位","原表别称","最近核查","访问结果","下次复查","来源","核对依据"];rows=D.publishers.map(x=>[x.name,Object.keys(x.aliases||{}).join("、")||"—",date(x.checked),x.outcome||"待查",date(x.next_check),external("入口 ↗",x.url),external("依据 ↗",x.website_basis)]);note="官网及可用栏目逐项核对。未核实的网址不参与下载。"}
 if(tab==="来源访问"){headers=["来源","机构","条件","最近状态","最近成功","异常","入口"];rows=D.sources.map(x=>[x.id,x.agency,({direct_file:"开放附件",viewer_only:"仅阅读",metadata_only:"仅书目"})[x.access]||x.access,state[x.status]||x.status,date(x.success),x.error,external("来源 ↗",x.url)]);note="最近一次成功与最近请求的结果分别保留。失效链接不会清除已存文件。"}
 $("scopeNote").replaceChildren(el("h2","",tab+" · "+rows.length),el("p","quiet",note));$("scopeTable").replaceChildren(table(headers,rows))
}
function renderReviews(){
 const query=clean($("reviewQuery").value),kind=$("reviewKind").value;
 reviewSet=D.reviews.filter(r=>(!kind||kind===r.category)&&clean(JSON.stringify(r)).includes(query));
 const rows=reviewSet.slice(reviewPage*25,reviewPage*25+25).map(r=>[badge(category[r.category]||r.category,r.severity<=1?"bad":"alert"),r.target_title||r.candidate_title||r.source_id||r.id.slice(0,8),r.reason,state[r.state],btn("核对证据",()=>reviewDetail(r.id))]);
 $("reviewList").replaceChildren(el("p","quiet",fmt(reviewSet.length)+" 条记录"),table(["类别","资料 / 来源","原因","状态","操作"],rows));
 $("reviewLinks").replaceChildren(btn("导出当前待办 ↓",()=>csv("review",reviewSet,["id","category","reason","state","target_id","hash","evidence"])));
 pages($("reviewPages"),reviewSet.length,reviewPage,p=>{reviewPage=p;renderReviews();$("reviews").scrollIntoView()})
}
function evidence(x){try{return JSON.stringify(JSON.parse(x),null,2)}catch{return x||"无补充信息"}}
async function reviewDetail(id){
 const r=points.get(id);if(!r)return;
 const list=[el("h2","",r.reason),dl({"编号":id,"异常":category[r.category]||r.category,"资料":r.target_title||r.candidate_title,"来源":r.source_id,"书目 ID":r.target_id,"候选 ID":r.candidate_id,"文件":r.hash}),el("pre","",evidence(r.evidence))];
 if(r.target_id)list.push(btn("查看资料和版本",()=>item(r.target_id)));
 if(!live)list.push(el("p","mark","静态快照只读。可在项目目录运行下方命令核对依据，再通过本地管理页处理。"),el("code","",".\\.venv\\Scripts\\deeparchive.exe review show "+id));
 else{
  const select=el("select");select.setAttribute("aria-label","决定");for(const [v,t] of Object.entries({defer:"稍后处理",confirm:"确认匹配",reject:"否决匹配",reassign:"改配到另一书目",source:"补充来源"}))option(select,v,t);
  const target=el("input"),note=el("textarea"),source=el("input");
  target.placeholder="目标书目 ID";target.value=r.target_id||"";note.placeholder="填写依据与理由";source.placeholder="已登记的公开来源网址";
  const submit=btn("记录决定",async()=>{if(!note.value.trim()){note.focus();return}note.setCustomValidity("");try{const reply=await admin({action:"decide",id,choice:select.value,target:target.value.trim(),source:source.value.trim(),reason:note.value});if(reply){$("drawer").close();await refresh()}}catch(e){message.textContent=e.message}},"primary");
  const message=el("p","quiet");
  list.push(el("h3","","本地复核"),select,target,source,note,submit,message);
  const detail=await api("/admin/review/"+id);
  if(detail.source?.page)list.push(external("查看原始来源 ↗",detail.source.page));
  list.push(el("h3","","页内证据"),el("pre","",JSON.stringify(detail.pages,null,2)),el("h3","","已有匹配"),el("pre","",JSON.stringify(detail.links,null,2)))
 }
 panel(...list)
}
function timeline(){
 $("history").replaceChildren(table(["开始时间","学期","周期 ID","状态","退出码","报告"],D.history.map(r=>[date(r.started),term(r.term),r.id,state[r.state]||r.state,r.exit_code,!live&&r.ended&&r.has_report?a("查看快照 ↗",prefix+"reports/runs/"+r.id+"/index.html"):"—"])));
 $("batches").replaceChildren(table(["批次","时间","各状态计数"],D.batches.map(x=>{let b=JSON.parse(x.detail);return [b.batch,date(b.at),Object.entries(b.counts).map(([k,n])=>(state[k]||k)+" "+n).join(" / ")]})));
 $("decisions").replaceChildren(table(["时间","操作者","决定","理由","操作"],D.decisions.map(r=>[date(r.decided),r.operator,r.action,r.reason,live&&!r.undo_of?btn("撤销",async()=>{const reason=prompt("请填写撤销理由");if(reason){await admin({action:"undo",id:r.id,reason});await refresh()}}):r.id.slice(0,8)])));
 $("changes").replaceChildren(table(["时间","变更","资料 ID","详情"],D.events.map(r=>[date(r.at),r.kind,r.ref,btn("查看变更",()=>panel(el("h2","","变更证据"),el("pre","",evidence(r.detail))))])))
}
function csv(filename,rows,keys){
 function escape(x){let t=String(x??"");if(/^\s*[=+\-@＝＋－＠]/.test(t))t="'"+t;if(/^(0\d|\d{11,})/.test(t))t="\u200b"+t;return '"'+t.replace(/"/g,'""')+'"'}
 const out=[keys.join(","),...rows.map(r=>keys.map(k=>escape(r[k])).join(","))].join("\r\n");
 const url=URL.createObjectURL(new Blob(["\ufeff",out],{type:"text/csv;charset=utf-8"})),link=a("",url);link.download=filename+".csv";link.click();setTimeout(()=>URL.revokeObjectURL(url),10000)
}
$("download").onclick=()=>csv("DeepArchive",found,["id","title","publisher","grade","volume","kind","edition","isbn","access","check","match","missing_parts","companion","use_scope"]);
$("reset").onclick=()=>choose("");$("q").oninput=()=>renderBooks();$("hasPdf").onchange=$("order").onchange=()=>renderBooks();
$("reviewQuery").oninput=$("reviewKind").onchange=()=>{reviewPage=0;renderReviews()};
$("close").onclick=()=>$("drawer").close();for(const e of document.querySelectorAll("[data-tab]"))e.onclick=()=>go(e.dataset.tab);
let token="",sessionReady=false;
async function api(url,body){
 const options={headers:{"X-Archive-Token":token},cache:"no-store",credentials:"same-origin"};
 if(body){options.method="POST";options.body=JSON.stringify(body);options.headers["Content-Type"]="application/json"}
 const res=await fetch(url,options),x=await res.json();if(!res.ok)throw Error(x.error||"请求未通过");return x
}
async function admin(data){
 const response=await api("/admin/actions",data);
 if(!response.queued){showMessage("已完成");return response.result||response}
 showMessage("已提交给本机写入队列");
 for(let i=0;i<60;i++){
  await new Promise(resolve=>setTimeout(resolve,500));
  const reply=await api("/admin/results/"+response.queued);
  if(reply.pending)continue;
  if(!reply.ok)throw Error(reply.error);
  showMessage("操作完成");return reply.result
 }
 showMessage("操作仍在排队，可稍后查看运行记录");return null
}
async function refresh(){
 if(tickBusy||$("drawer").open)return;tickBusy=true;
 try{D=await api("/admin/data");start();sessionReady=true;$("liveControls").hidden=false;$("banner").replaceChildren()}
 finally{tickBusy=false}
}
async function poll(){
 if(!sessionReady)return;
 const current=await api("/admin/progress"),p=current.progress||{};
 $("liveState").textContent=(current.paused?"已暂停":state[current.run?.state]||"空闲")+" · 待执行 "+fmt(current.due);
 $("liveBytes").textContent="本轮传输 "+size(p.bytes||0)+" · "+Object.keys(p.active||{}).length+" 个传输中 · 余量 "+size(current.disk.free);
 $("pause").disabled=current.paused||current.run?.state!=="running";$("resume").disabled=!current.paused&&current.run?.state==="running";
 if(!tickBusy&&!$("drawer").open&&!$("importForm").open&&(current.run?.state!==D.status.run.state||current.run?.id!==D.status.run.id))await refresh()
}
function failure(e){showMessage(e.message||String(e))}
async function initLive(){
 token=new URLSearchParams(location.hash.slice(1)).get("admin")||sessionStorage.getItem("archive-session")||"";
 history.replaceState(null,"",location.pathname);
 if(token)sessionStorage.setItem("archive-session",token);
 try{await refresh();await poll()}catch(e){$("banner").append(el("div","mark warn","需要本机管理会话。请使用 serve 打开的管理页或填入当前管理令牌。"));const input=el("input");input.type="password";input.placeholder="管理令牌";$("banner").append(input,btn("进入管理页",()=>{sessionStorage.setItem("archive-session",input.value);location.reload()}));return}
 for(const action of ["pause","resume","retry"])$(action).onclick=async()=>{try{await admin({action});await poll()}catch(e){failure(e)}};
 $("ingest").onclick=()=>$("importForm").showModal();$("cancelImport").onclick=()=>$("importForm").close();
 $("localPath").oninput=()=>$("submitImport").disabled=true;
 async function importFiles(dry){try{const result=await admin({action:"ingest",path:$("localPath").value,dry_run:dry});
 $("preview").textContent=JSON.stringify(result,null,2);$("submitImport").disabled=!dry||!result;if(!dry)await refresh()}catch(e){$("preview").textContent=e.message}}
 $("tryImport").onclick=()=>importFiles(true);$("submitImport").onclick=()=>importFiles(false);setInterval(()=>poll().catch(failure),4000)
}
if(live)initLive().catch(failure);else start();
