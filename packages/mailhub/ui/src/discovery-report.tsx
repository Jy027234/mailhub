import {Plan,Desk,WorkBrief,type Agenda} from "./workday.js";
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
  id?: string; day: string; clock: string; title: string;
}
export interface Discovery {
  title: string; as_of: string; period: string; summary: string; model: string;
  business: number; visible: number; total?: number; coverage_gap?: boolean; scope: string; limits: string;
  markdown: string;
  agenda?:Agenda;
  priorities: { id?:string;high?:boolean;reason?:string;title: string; text: string; source: string; due?: string; estimated?: boolean }[];
  groups: {
    id?: string; category: string; name: string; status: string; latest: string;
    summary: string; detail: string; action: string; sources: Source[]; tasks?: Task[];
  }[];
  review?: Source[];
  events?: CalendarEvent[];
}
export interface Tracking {
  enabled: boolean; running: boolean; last_sync: string | null; remaining: number;
  interval: number; folders: string[]; retry: number; error: string | null;
  excluded: number; duplicates: number; oversize: number; scope: string;
}
export type Save = (path: string, body: Record<string, unknown>) => Promise<boolean>;
export type TrackerTab = "summary" | "tasks" | "calendar" | "dedicated";

interface Props {
  report?: Discovery;
  tracking?: Tracking;
  tab: TrackerTab;
  open: (id: string) => void;
  save: Save;
  busy: boolean;
  onGateway: () => void;
  model: string;
}

function TrackerActions({report,tracking,save,busy,model,onGateway}: Props) {
  if (!tracking) return null;
  const time = tracking.last_sync && new Date(tracking.last_sync).toLocaleString("zh-CN", {
    month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",timeZone:"Asia/Shanghai",hour12:false,
  });
  const enabled = tracking.enabled;
  const problem = tracking.error?.startsWith("model_gateway") ? "模型请求未完成，请检查模型连接。"
    : tracking.error === "project_analysis_failed" ? "部分邮件的分析未通过原文核对。"
    : "邮件检查未完成，请检查网络和邮箱连接。";
  return <>
    <div className="tracker-status">
      <span className={enabled && !tracking.error ? "is-live" : ""}>
        <b>{tracking.running ? "正在检查邮件…" : enabled ? "自动跟踪中" : "自动跟踪已关闭"}</b>
        {time && <span>上次检查 {time}</span>}
        {enabled && <span>每 {tracking.interval} 分钟</span>}
      </span>
      <div>
        {report?.events && <button type="button" disabled={busy || tracking.running || !model} onClick={() => void save("sync",{})}>立即检查</button>}
        {model || enabled
          ? <button type="button" disabled={busy} onClick={() => void save("automation",{enabled:!enabled})}>{enabled ? "暂停跟踪" : "开启自动跟踪"}</button>
          : <button type="button" onClick={onGateway}>连接模型</button>}
      </div>
    </div>
    {!enabled && <p className="project-panel__meta">开启后，本机服务每 {tracking.interval} 分钟只读检查{tracking.folders.join("和")}，将业务邮件和附件的脱敏节选交给所配置的模型，自动归类并更新待办。</p>}
    {(tracking.error || tracking.retry > 0) && <p role="alert" className="project-panel__warning">
      {problem} {tracking.retry > 0 && tracking.retry + " 封待重试。"}{enabled ? "下次检查将自动重试。" : "请手动重试。"}
    </p>}
    {tracking.remaining > 0 && <p className="project-panel__meta">还有 {tracking.remaining} 封待处理，已保存当前进度。</p>}
  </>;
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
  const lastJump=useRef<typeof jump>(undefined);
  useEffect(()=>{
    if(tab!=="summary"||!jump||jump===lastJump.current)return;
    const found=Array.from(root.current?.querySelectorAll<HTMLDetailsElement>("details[data-group]")??[]).find(d=>d.dataset.group===jump.id);
    if(found){lastJump.current=jump;found.open=true;found.scrollIntoView?.({block:"start"});}
  },[jump,tab]);
  const [showDone, setShowDone] = useState(false);
  // Use the report's selection, including any changes after a task is completed or rescheduled.
  const priorityFor = (group: Discovery["groups"][number], task?: Task) =>
    report?.priorities.some(item => item.high!==false && item.title === group.name && (task
      ? !task.done && task.source === item.source && task.text === item.text
      : group.sources.some(source => source.id === item.source))) ?? false;
  const tasks = (report?.groups ?? []).flatMap(g => (g.tasks ?? []).map(t => ({name:g.name,t,priority:priorityFor(g,t)})))
    .sort((a,b) => (agenda?.meta[a.t.id]?.rank??9999)-(agenda?.meta[b.t.id]?.rank??9999)||Number(b.priority)-Number(a.priority)||(a.t.due ?? "9999").localeCompare(b.t.due ?? "9999"));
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
  const categories = [...new Set(report?.groups.map(group => group.category))];
  return <Plan.Provider value={{agenda,scope}}><article ref={root} className="discovery" aria-label="项目汇总报告">
    <TrackerActions {...props}/>
    {tab === "calendar" ? <ProjectCalendar selectedDay={calendarDay} setDay={changeDay} report={report} tasks={tasks} save={save} open={open} busy={busy}/> :
     tab === "tasks" ? <>
       <div className="project-panel__row">
         <h2>项目待办 · {openTasks.length}</h2>
         <label><input type="checkbox" checked={showDone} onChange={e => setShowDone(e.target.checked)}/> 显示已完成</label>
       </div>
       <p className="project-panel__meta">可调整日期或勾选完成。日期按北京时间显示，推算的期限标记为预计。</p>
       <div className="desk-filters">{["全部","只看高优先级",...(agenda?["我负责的项目","待确认","等待回复"]:[]),"已逾期","未排期"].map(f=><button type="button" key={f} aria-pressed={filter===f} onClick={()=>filterBy(f)}>{f}</button>)}</div>
       {shown.map(({name,t,priority}) => <TaskLine key={t.id} task={t} priority={priority} name={name} save={save} busy={busy} open={open}/>)}
       {!shown.length && <p className="tracker-empty">目前没有待办事项。</p>}
     </> : !report ? <p className="tracker-empty">开启跟踪后，系统会从当前邮箱发现项目，也会将后续回复归入已有项目。</p> : <>
    {agenda&&<WorkBrief agenda={agenda} open={open}/>}
    <header>
      <div>
        <p className="discovery__date">{report.period}　·　邮箱分析</p>
        <h2>{report.title}</h2>
      </div>
      <a className="resume-screening__button resume-screening__button--secondary"
        href={"data:text/markdown;charset=utf-8," + encodeURIComponent(report.markdown)}
        download={"项目汇总报告-" + report.as_of.replaceAll("-", "") + ".md"}>下载报告</a>
    </header>
    <p className="discovery__lead">{report.summary}</p>
    <details className="discovery__scope">
      <summary>可见 {report.visible} 封，累计归档 {report.business} 封业务邮件 · {!report.coverage_gap && report.total === report.visible ? "查看分析范围" : "仅覆盖部分历史"}</summary>
      <p>{report.scope}</p>
      {tracking && <p>已排除 {tracking.excluded} 封 · 重复 {tracking.duplicates} 封 · 超出大小限制 {tracking.oversize} 封</p>}
      <p>{report.model}　·　{report.limits}</p>
    </details>
    {report.priorities.length>0 && <section className="discovery__priorities" aria-label="优先跟进">
      {report.priorities.map((item,i) => <div className={"work-card"+(item.high===false?" is-suggestion":"")} key={item.id||item.source+i}>
        <button type="button" className="work-source" onClick={() => open(item.source)}>
          <span className="discovery__priority-header">{item.high===false?"建议跟进":<PriorityBadge/>}<span>查看原件 ↗</span></span>
          <strong>{item.title}</strong>
          <span>{item.due && <b>{item.estimated ? "预计 " : "到期 "}{item.due}　</b>}{item.text}</span>
          {item.reason&&<small>{item.reason}</small>}
        </button>
        {agenda&&desk&&<button type="button" className="work-follow" onClick={()=>desk.ask({label:item.title+" · "+item.text,scope,source:item.source,task:item.id})}>交给 Frontdesk →</button>}
      </div>)}
    </section>}
    {!!report.review?.length && <details className="discovery__archive">
      <summary>归属待核对 · {report.review.length} 封</summary>
      {report.review.map(s => <button type="button" key={s.id} onClick={()=>open(s.id)}>{s.date}　{s.label} · {s.subject || "无主题"}</button>)}
    </details>}
    {categories.map(category => <section className="discovery__section" key={category}>
      <h3>{category}</h3>
      {report.groups.filter(group => group.category === category).map(group =>
        <details open={expanded.current.has(group.id||group.name)} onToggle={e=>{
          const key=group.id||group.name;
          if(e.currentTarget.open)expanded.current.add(key);else expanded.current.delete(key);
        }} data-group={group.id} className="discovery__group" key={group.id || group.name}>
          <summary onClick={e=>{
            const data=desk?.personal.data;
            if(group.id&&data?.auto&&!data.paused&&!data.temporary&&!(e.currentTarget.parentElement as HTMLDetailsElement).open)
              void desk?.observe?.(data.scope,group.id).catch(()=>{/* Optional interaction counts must not interrupt opening a project. */});
          }}>
            <span className="discovery__row">
              <strong>{priorityFor(group) && <PriorityBadge/>}{group.name}</strong>
              <span>{group.latest.slice(5).replace("-", "/")} · {group.sources.length} 封{group.tasks && " · "+group.tasks.filter(t=>!t.done).length+" 项待办"}</span>
            </span>
            <span className="discovery__status">{group.status}</span>
          </summary>
          <div className="discovery__body">
            <p>{group.summary}</p>
            {desk&&agenda&&<button type="button" onClick={()=>desk.ask({scope,group:group.id,label:group.name})}>就这个项目提问 →</button>}
            {group.detail && <p>{group.detail}</p>}
            {group.tasks ? group.tasks.filter(t=>!t.done).map(t=><TaskLine key={t.id} task={t} priority={priorityFor(group,t)} save={save} busy={busy} open={open}/>)
              : <p><strong>建议跟进　</strong>{group.action}</p>}
            <div className="discovery__evidence">
              {group.sources.filter(s => s.label).slice(0,5).map(s =>
                <button key={s.id} type="button" onClick={() => open(s.id)}>{s.date.slice(0,5).replace("-", "/")} {s.label} ↗</button>)}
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
      )}
    </section>)}
    </>}
  </article></Plan.Provider>;
}
