import { isHosted } from "./hosted-account.js";
import { ArrowClockwiseIcon } from "@phosphor-icons/react/dist/csr/ArrowClockwise";
import { DotsThreeIcon } from "@phosphor-icons/react/dist/csr/DotsThree";
import { ArrowRightIcon } from "@phosphor-icons/react/dist/csr/ArrowRight";
import { ArrowUpRightIcon } from "@phosphor-icons/react/dist/csr/ArrowUpRight";
import { DownloadSimpleIcon } from "@phosphor-icons/react/dist/csr/DownloadSimple";
import { CaretDownIcon } from "@phosphor-icons/react/dist/csr/CaretDown";
import { CaretRightIcon } from "@phosphor-icons/react/dist/csr/CaretRight";
import {Plan,Desk,WorkBrief,type Agenda,type ProjectMark} from "./workday.js";
import { useContext,useEffect,useRef,useState } from "react";
import { PriorityBadge, ProjectCalendar, TaskLine } from "./project-calendar.js";
import "./discovery-report.css";

export interface Source {
  id: string; date: string; at?: string; direction: string; subject: string;
  label: string; progress?: string; quote?: string; partial?: boolean;
}
export interface Task {
  id: string; text: string; done: boolean; due: string | null; estimated: boolean;
  source: string; closed_by?: string; completion?: string; date_source?: string; quote?: string;
}
export interface CalendarEvent {
  id?: string; day: string; clock: string; title: string; remind?: boolean;
}
export interface Discovery {
  title: string; as_of: string; period: string; summary: string; model: string;
  business: number; visible: number; total?: number; coverage_gap?: boolean; scope: string; limits: string;
  markdown: string;
  agenda?:Agenda;
  priorities: { id?:string;high?:boolean;reason?:string;title: string; text: string; source: string; due?: string; estimated?: boolean }[];
  groups: {
    id?: string; priority_mark?:ProjectMark; category: string; name: string; status: string; latest: string;
    summary: string; detail: string; action: string; sources: Source[]; tasks?: Task[];
  }[];
  review?: Source[];
  assignments?: {id:string; token:string; subject:string; date:string; project:string}[];
  events?: CalendarEvent[];
  calendar_channel?: string;
  calendar_receipts?: Record<string, {at:string;channel:string;result:string;retry?:string}>;
}
export interface Tracking {
  enabled: boolean; running: boolean; last_sync: string | null; remaining: number;
  interval: number; folders: string[]; retry: number; error: string | null;
  excluded: number; duplicates: number; oversize: number; scope: string;
}
export type Save = (path: string, body: Record<string, unknown>) => Promise<boolean>;
export type TrackerTab = "summary" | "tasks" | "calendar" | "dedicated";

interface Props {
  tabs?: React.ReactNode;
  previewCalendar?: import("./project-calendar.js").PreviewCalendar;
  report?: Discovery;
  tracking?: Tracking;
  tab: TrackerTab;
  open: (id: string) => void;
  save: Save;
  busy: boolean;
  onGateway: () => void;
  model: string;
}

function TrackerActions({tabs,report,tracking,save,busy,model,onGateway}: Props) {
  const menu=useRef<HTMLDetailsElement>(null);
  if (!tracking) return <>{tabs}</>;
  const time = tracking.last_sync && new Date(tracking.last_sync).toLocaleString("zh-CN", {
    month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",timeZone:"Asia/Shanghai",hour12:false,
  });
  const enabled = tracking.enabled;
  const problem = tracking.error?.startsWith("model_gateway") ? "模型请求未完成，请检查模型连接。"
    : tracking.error === "project_analysis_failed" ? "部分邮件的分析未通过原文核对。"
    : "邮件检查未完成，请检查网络和邮箱连接。";
  return <>
    <div className="tracker-bar">
      {tabs}
      <div className="tracker-status">
        <span className={enabled && !tracking.error ? "is-live" : ""} title={time?"上次检查 "+time:""}>
          <b>{tracking.running?"正在检查…":enabled?"自动跟踪中":"跟踪已暂停"}</b>
          {time&&<time> · {time.slice(-5)}</time>}
        </span>
        {report?.events && <button type="button" title="立即检查" aria-label="立即检查" disabled={busy || tracking.running || !model} onClick={() => void save("sync",{})}><ArrowClockwiseIcon size={21}/></button>}
        <details ref={menu} onBlur={e=>{if(!e.currentTarget.contains(e.relatedTarget))e.currentTarget.open=false}}
          onKeyDown={e=>{if(e.key==="Escape"){e.currentTarget.open=false;e.currentTarget.querySelector("summary")?.focus()}}}>
          <summary aria-label="跟踪设置" title="跟踪设置"><DotsThreeIcon size={23} weight="bold"/></summary>
          <div>
            {time&&<span>上次检查 {time}</span>}
            {enabled&&<span>每 {tracking.interval} 分钟检查</span>}
            <button type="button" disabled={busy} onClick={()=>{
              if(menu.current) menu.current.open=false;
              if(model||enabled) void save("automation",{enabled:!enabled}); else onGateway();
            }}>{enabled?"暂停跟踪":model?"开启自动跟踪":"连接模型"}</button>
          </div>
        </details>
      </div>
    </div>
    {!enabled && <p className="project-panel__meta">开启后，{isHosted() ? "工作台" : "本机服务"}每 {tracking.interval} 分钟只读检查{tracking.folders.join("和")}，将业务邮件和附件的脱敏节选交给所配置的模型，自动归类并更新待办。</p>}
    {(tracking.error || tracking.retry > 0) && <p role="alert" className="project-panel__warning">
      {problem} {tracking.retry > 0 && tracking.retry + " 封待重试。"}{enabled ? "下次检查将自动重试。" : "请手动重试。"}
    </p>}
    {tracking.remaining > 0 && <p className="project-panel__meta">还有 {tracking.remaining} 封待处理，已保存当前进度。</p>}
  </>;
}

type Group = Discovery["groups"][number];
type Priority = Discovery["priorities"][number];

function ReviewMail({source, groups, open, save, busy}: Pick<Props, "open"|"save"|"busy"> & {source:Source; groups:Group[]}) {
  const [target, setTarget] = useState("");
  const [name, setName] = useState("");
  const create = target === "new";
  const title = source.subject || "无主题";
  const valid = create ? !!name.trim() : !!target && groups.some(group=>group.id===target);
  return <li>
    <button className="assignment-original" type="button" onClick={()=>open(source.id)}>
      <span>{source.date} · {source.direction} · {source.label}</span>{title} <ArrowUpRightIcon size={16}/>
    </button>
    <form onSubmit={event=>{
      event.preventDefault();
      if (!busy && valid) void save("assignment", {id:source.id, ...(create
        ? {action:"new", name:name.trim()} : {action:"existing", project:target})});
    }}>
      <select aria-label={"选择归属项目 · "+title} disabled={busy} value={target} onChange={e=>setTarget(e.target.value)}>
        <option value="">选择项目</option>
        <option value="new">＋ 新建项目</option>
        {groups.filter(group=>group.id).map(group=><option value={group.id} key={group.id}>{group.name}</option>)}
      </select>
      {create && <input aria-label={"新项目名称 · "+title} placeholder="新项目名称" maxLength={90} value={name} disabled={busy}
        onChange={e=>setName(e.target.value)}/>}
      <button className="resume-screening__button resume-screening__button--primary" type="submit" disabled={busy || !valid}>{create?"新建并归入":"归入项目"}</button>
      <button type="button" disabled={busy} onClick={()=>void save("assignment",{id:source.id,action:"ignore"})}>忽略</button>
    </form>
  </li>;
}

// Preserve the model's ordering and distinct actions, even if they share a source.
function focusProjects(report?:Discovery) {
  const projects = new Map<Group, Priority[]>();
  if (!report) return projects;
  for (const item of report.priorities) {
    const named = report.groups.filter(g=>g.name===item.title);
    const group = named.find(g => g.tasks?.some(t => item.id ? t.id===item.id : t.source===item.source && t.text===item.text))
      ?? named.find(g=>g.sources.some(s=>s.id===item.source)) ?? named[0];
    if (!group) continue;
    const items = projects.get(group) ?? [];
    if (!items.some(p=>item.id && p.id ? p.id===item.id : p.text===item.text && p.source===item.source))
      items.push(item);
    projects.set(group,items);
  }
  return projects;
}

// Prefer a complete opening clause over cutting through a model number or date.
function actionPreview(text:string) {
  if (text.length <= 35) return text;
  const clause = text.match(/^([^。；]{13,44}?)[，；](?=.{10})/u)?.[1];
  return clause && !/^(如果|若|除非|仅当|如未|一旦|待.+后)/.test(clause) ? clause + "…" : text;
}

function FocusActions({group,items,open}:{group:Group;items:Priority[];open:Props["open"]}) {
  const {scope,agenda}=useContext(Plan);
  const desk=useContext(Desk);
  const [choice,select]=useState<Priority>();
  const [expanded,setExpanded]=useState(false);
  const visible=expanded?items:items.slice(0,2);
  const active=visible.find(p=>choice && (p.id ? p.id===choice.id : p.source===choice.source && p.text===choice.text));
  const current=active??items[0];
  return <div className="work-actions">
    <div className="work-selection">
      {group.status&&<p className="work-subject">{group.status}</p>}
      {items.length>1 && <small role="status">跟进第 {items.indexOf(current)+1} 项</small>}
    </div>
    <ol>{visible.map((item,i)=><li key={item.id||item.source+i}>
      <button type="button" aria-expanded={item===active} aria-current={item===current} aria-label={"任务 "+(i+1)+" · "+item.text}
        onClick={()=>select(item===active?undefined:item)} title="查看完整任务与跟进依据">
        <b>{i+1}</b>
        <span><span className="work-preview">{item===active?item.text:actionPreview(item.text)}</span>
          {item.due&&<time>{item.estimated?"预计 ":"到期 "}{item.due}</time>}
          {item===active&&item.reason&&<small>{item.reason}</small>}
        </span>
      </button>
    </li>)}</ol>
    {items.length>2&&<button type="button" className="work-more" aria-expanded={expanded} onClick={()=>{
      if(expanded&&active&&items.indexOf(active)>=2)select(undefined);
      setExpanded(!expanded);
    }}>{expanded?"收起":"展开剩余 "+(items.length-2)+" 项"}</button>}
    <div className="work-links">
      <button type="button" aria-label={(current.high===false?"建议跟进":"高优先级")+" · "+group.name+" · 查看原件 "+(items.indexOf(current)+1)}
        onClick={()=>open(current.source)}>查看原件<ArrowUpRightIcon size={17}/></button>
      {desk&&agenda&&<button type="button" aria-label={"交给 Frontdesk · "+group.name+" · 第 "+(items.indexOf(current)+1)+" 项"} onClick={()=>desk.ask({label:group.name+" · "+current.text,scope,source:current.source,task:current.id})}>
        交给 Frontdesk<ArrowRightIcon size={18}/></button>}
    </div>
  </div>
}

export function DiscoveryReport(props: Props) {
  const {report,tracking,tab,open,save,busy} = props;
  const desk=useContext(Desk);
  const agenda=report?.agenda;
  const scope=tracking?.scope??"";
  const [calendarDay,changeDay]=useState<string>();
  const expanded=useRef(new Set<string>());
  const [filter,filterBy]=useState("全部");
  const root=useRef<HTMLElement>(null);
  const jump=desk?.jump;
  const [weekly,setWeekly]=useState(false);
  const lastJump=useRef<typeof jump>(undefined);
  useEffect(()=>{
    if(tab!=="summary"||!jump||jump===lastJump.current)return;
    if(weekly){setWeekly(false);return;}
    const found=Array.from(root.current?.querySelectorAll<HTMLDetailsElement>("details[data-group]")??[]).find(d=>d.dataset.group===jump.id);
    if(found){lastJump.current=jump;const category=found.closest<HTMLDetailsElement>(".work-category");if(category)category.open=true;found.open=true;found.scrollIntoView?.({block:"start"});}
  },[jump,tab,weekly,report]);
  const [showDone, setShowDone] = useState(false);
  const [byDate, sortByDate] = useState(false);
  // The summary can select fewer actions than the full ranked agenda.
  const priorityFor = (group: Group, task?: Task) => {
    if(task && agenda?.meta[task.id]) return !task.done && agenda.meta[task.id].high;
    return report?.priorities.some(item => item.high!==false && item.title === group.name && (task
      ? !task.done && task.source === item.source && task.text === item.text
      : group.sources.some(source => source.id === item.source))) ?? false;
  };
  const rank=(task:Task)=>agenda?.meta[task.id]?.rank??9999;
  const tasks = (report?.groups ?? []).flatMap(g => (g.tasks ?? []).map(t => ({group:g,name:g.name,t,priority:priorityFor(g,t)})))
    .sort((a,b) => rank(a.t)-rank(b.t)||Number(b.priority)-Number(a.priority)||(a.t.due ?? "9999").localeCompare(b.t.due ?? "9999"));
  const openTasks = tasks.filter(({t}) => !t.done);
  const shown=(showDone?tasks:openTasks).filter(({t,priority})=>{
    const info=agenda?.meta[t.id];
    switch(filter){
      case "只看高优先级":return priority;
      case "我负责的项目":return info?.mine;
      case "待确认":return t.estimated||!info?.mine;
      case "等待回复":return info?.waiting;
      case "未排期":return !t.due;
      case "已逾期":return t.due&&t.due<report!.as_of&&!t.done;
      default:return true;
    }
  });
  const grouped = new Map<Group,typeof shown>();
  for (const row of shown) {
    if (!grouped.has(row.group)) grouped.set(row.group,[]);
    grouped.get(row.group)!.push(row);
  }
  const taskRow = ({name,t,priority}:typeof shown[number]) => <TaskLine compact key={t.id} task={t} priority={priority} name={name} hideName={!byDate} save={save} busy={busy} open={open}/>;
  const priorities=focusProjects(report);
  const others=(report?.groups??[]).filter(group=>!priorities.has(group));
  const categories=[...new Set(others.map(group=>group.category))];
  const renderGroup=(group:Group,items?:Priority[])=>(
        <details open={expanded.current.has(group.id||group.name)} onToggle={e=>{
          const key=group.id||group.name;
          if(e.currentTarget.open)expanded.current.add(key);else expanded.current.delete(key);
        }} data-group={group.id} className={"discovery__group"+(items?" work-feature":"")} key={group.id || group.name}>
          <summary onClick={e=>{
            const data=desk?.personal.data;
            if(group.id&&data?.auto&&!data.paused&&!data.temporary&&!(e.currentTarget.parentElement as HTMLDetailsElement).open)
              void desk?.observe?.(data.scope,group.id).catch(()=>{/* Optional interaction counts must not interrupt opening a project. */});
          }}>

            {items?<><span className="work-badge-row">{items.some(i=>i.high!==false)?<PriorityBadge/>:<span>建议跟进</span>}<CaretDownIcon size={18}/></span>
              <strong>{group.name}</strong></>:<>
            <span className="discovery__row">
              <strong>{priorityFor(group) && <PriorityBadge/>}{group.name}</strong>
              <span>{group.priority_mark==="lower"&&"普通跟踪 · "}{group.latest.slice(5).replace("-", "/")} · {group.sources.length} 封{group.tasks && " · "+group.tasks.filter(t=>!t.done).length+" 项待办"}</span>
            </span>
            <span className="discovery__status">{group.status}</span>

            <CaretDownIcon className="project-caret" size={19}/></>}
          </summary>
          <div className="discovery__body">
            {group.summary&&<p>{group.summary}</p>}
            {desk&&agenda&&<button type="button" onClick={()=>desk.ask({scope,group:group.id,label:group.name})}>就这个项目提问 <ArrowRightIcon size={16}/></button>}
            {desk&&agenda&&!agenda.paused&&group.id&&group.priority_mark&&<div className="work-tools">
              <small>{group.priority_mark==="pin"?"项目已置顶":"项目优先级已降低"}</small>
              <button type="button" disabled={!!desk.personal.busy} onClick={async()=>{
                if(await desk.personal.change("reset_project_rank",{project:group.id}))desk.refresh();
              }}>恢复项目自动排序</button>
            </div>}
            {group.detail && group.detail!==group.summary && <p>{group.detail}</p>}
            {group.tasks ? group.tasks.filter(t=>!t.done).sort((a,b)=>rank(a)-rank(b)).map(t=><TaskLine key={t.id} task={t} priority={priorityFor(group,t)} save={save} busy={busy} open={open}/>)
              : <p><strong>建议跟进　</strong>{group.action}</p>}
            <div className="discovery__evidence">
              {group.sources.filter(s => s.label).slice(0,5).map(s =>
                <button key={s.id} type="button" onClick={() => open(s.id)}>{s.date.slice(0,5).replace("-", "/")} {s.label} <ArrowUpRightIcon size={16}/></button>)}
            </div>
            <details className="discovery__archive">
              <summary>全部往来 · {group.sources.length} 封</summary>
              <div className="desk-timeline">
              {[...group.sources].sort((a,b)=>(b.at||"").localeCompare(a.at||"")).map(s => <button key={s.id} type="button" onClick={() => open(s.id)}>
                <span>{s.date}　{s.direction}{s.partial && " · 部分解析"}</span>{s.subject || "无主题"}
                {s.progress && <small>{s.progress}</small>}
                {s.quote && <small>“{s.quote}”</small>}
              </button>)}
              </div>
            </details>
          </div>
        </details>
  );
  return <Plan.Provider value={{agenda,scope}}><article ref={root} className="discovery" aria-label="项目汇总报告">
    <TrackerActions {...props}/>
    {tab === "calendar" ? <ProjectCalendar previewCalendar={props.previewCalendar} selectedDay={calendarDay} setDay={changeDay} report={report} tasks={tasks} save={save} open={open} busy={busy}/> :
     tab === "tasks" ? <>
       <div className="project-panel__row">
         <h2>项目待办 · {openTasks.length}</h2>
         <label><input type="checkbox" checked={showDone} onChange={e => setShowDone(e.target.checked)}/> 显示已完成</label>
       </div>
       <div className="task-list-controls">
         <button type="button" aria-pressed={!byDate} onClick={()=>sortByDate(false)}>按项目</button>
         <button type="button" aria-pressed={byDate} onClick={()=>sortByDate(true)}>按到期日</button>
         <span role="status">显示 {shown.length} / {showDone?tasks.length:openTasks.length} 项</span>
         {(showDone||filter!=="全部") && <button type="button" onClick={()=>{filterBy("全部");setShowDone(false)}}>清除筛选</button>}
       </div>
       <div className="desk-filters">{["全部","只看高优先级",...(agenda?["我负责的项目","待确认","等待回复"]:[]),"已逾期","未排期"].map(f=><button type="button" key={f} aria-pressed={filter===f} onClick={()=>filterBy(f)}>{f}</button>)}</div>
       {byDate ? [...shown].sort((a,b)=>(a.t.due||"9999").localeCompare(b.t.due||"9999")).map(taskRow) :
         [...grouped].map(([group,rows],i)=><section className="task-group" key={group.id||i}>
           <h3>{group.name} <small>{rows.length} 项</small></h3>
           {rows.map(taskRow)}
         </section>)}
       {!shown.length && <p className="tracker-empty">{filter==="全部"?"目前没有待办事项。":"没有符合筛选条件的待办。"}</p>}
     </> : !report ? <p className="tracker-empty">开启跟踪后，系统会从当前邮箱发现项目，也会将后续回复归入已有项目。</p> : <>
    <WorkBrief agenda={agenda} checked={tracking?.last_sync} pending={report.review?.length} open={open} projects={priorities.size} actions={[...priorities.values()].flat().filter(item=>item.high!==false).length} weekly={weekly} onWeekly={setWeekly}>
      {priorities.size>0&&<section className="discovery__priorities" aria-label="优先跟进">
        {[...priorities].map(([group,items])=><article className="work-card" key={group.id||group.name}>
          {renderGroup(group,items)}
          <FocusActions group={group} items={items} open={open}/>
        </article>)}
      </section>}
    </WorkBrief>
    {(!!report.review?.length || !!report.assignments?.length) && <details className="discovery__assignments">
      <summary>归属待核对 · {report.review?.length ?? 0} 封{!!report.assignments?.length && "　可撤销 "+report.assignments.length+" 项"}</summary>
      <p className="project-panel__meta">{tracking?.running?"正在检查邮件，完成后可处理归属。":"归入项目后，后续回复会参考这次归属。忽略只移出待核对列表，原邮件会保留。"}</p>
      <ul>{report.review?.map(source=><ReviewMail key={source.id} source={source} groups={report.groups} open={open}
        save={save} busy={busy || !tracking?.scope || tracking.running}/>)}</ul>
      {!!report.assignments?.length && <>
        <h3>已处理的归属</h3>
        <ul>{report.assignments.map(item=><li key={item.token}>
          <button className="assignment-original" type="button" onClick={()=>open(item.id)}>
            <span>{item.date} · {item.project ? "已归入 "+item.project : "已忽略"}</span>{item.subject || "无主题"} <ArrowUpRightIcon size={16}/>
          </button>
          <button type="button" disabled={busy || !tracking?.scope || tracking.running}
            onClick={()=>void save("assignment",{id:item.id,action:"undo",token:item.token})}>撤销</button>
        </li>)}</ul>
      </>}
    </details>}

    <div className="work-section-head">
      <h2>{weekly?"项目报告":priorities.size?"其他项目":"全部项目"} {!weekly&&<span>{others.length}</span>}</h2>
      <a href={"data:text/markdown;charset=utf-8,"+encodeURIComponent(report.markdown)}
        download={"项目汇总报告-"+report.as_of.replaceAll("-","")+".md"}><DownloadSimpleIcon size={20}/>下载报告</a>
    </div>
    {!weekly&&categories.map(category=>{
      const groups=others.filter(g=>g.category===category);
      return <details className="work-category" key={category} open>
        <summary><CaretRightIcon size={18}/>{category}<span>{groups.length}</span></summary>
        {groups.map(group=>renderGroup(group))}
      </details>
    })}
    <p className="work-totals">共 {report.groups.length} 个项目　·　{openTasks.length} 项待办</p>
    <details className="discovery__scope">
      <summary>可见 {report.visible} 封，累计归档 {report.business} 封业务邮件 · {!report.coverage_gap && report.total === report.visible ? "查看分析范围" : "仅覆盖部分历史"}</summary>
      <p><strong>{report.title}</strong>　{report.period}</p><p>{report.summary}</p><p>{report.scope}</p>
      {tracking && <p>已排除 {tracking.excluded} 封 · 重复 {tracking.duplicates} 封 · 超出大小限制 {tracking.oversize} 封</p>}
      <p>{report.model}　·　{report.limits}</p>
    </details>

    </>}
  </article></Plan.Provider>;
}
