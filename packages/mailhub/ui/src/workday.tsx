import { EnvelopeSimpleIcon } from "@phosphor-icons/react/dist/csr/EnvelopeSimple";
import { ClockIcon } from "@phosphor-icons/react/dist/csr/Clock";
import { CaretRightIcon } from "@phosphor-icons/react/dist/csr/CaretRight";
import { ArrowsClockwiseIcon } from "@phosphor-icons/react/dist/csr/ArrowsClockwise";
import { CalendarBlankIcon } from "@phosphor-icons/react/dist/csr/CalendarBlank";
import { WarningCircleIcon } from "@phosphor-icons/react/dist/csr/WarningCircle";
import {createContext, useContext, useState} from "react";
import type {usePersonal} from "./assistant-panel.js";
import type {Task} from "./discovery-report.js";
import "./workday.css";

export interface Focus {scope:string; group?:string; task?:string; source?:string; label:string}
export type ProjectMark = "pin"|"lower"|null;
export interface Agenda {
  previous_at?:string;
  summary?:string; week?:string; risk?:string; at?:string; paused:boolean; coverage?:string; partial?:boolean;
  news:{project:string;source:string;at:string;text:string}[]; stalled:string[];
  meta:Record<string,{rank:number;high:boolean;reason:string;mark?:string;project_mark?:ProjectMark;mine:boolean;waiting:boolean}>;
}
export const Desk=createContext<{
  observe?:(scope:string,project:string)=>Promise<unknown>;
  jump?:{id:string};projects?:import("./project-panel.js").ProjectRequest;
  personal:ReturnType<typeof usePersonal>;
  ask:(focus:Focus,prompt?:string)=>void;
  refresh:()=>void;
} | null>(null);
export const Plan=createContext<{agenda?:Agenda;scope:string}>({scope:""});
export function TaskTools({task,name}:{task:Task;name?:string}) {
  const desk=useContext(Desk);
  const {agenda,scope}=useContext(Plan);
  if(!desk||!agenda||task.done) return null;
  const m=agenda.meta[task.id];
  const focus={scope,source:task.source,task:task.id,label:(name?name+" · ":"")+task.text};
  const change=async (action:string)=>{
    if(await desk.personal.change(action,{id:task.id})) desk.refresh();
  };
  return <div className="work-tools">
    {m?.reason&&<small>{m.reason}</small>}
    <button type="button" aria-label={"交给 Frontdesk · "+focus.label} onClick={()=>desk.ask(focus)}>交给 Frontdesk</button>
    <button type="button" aria-label={"核对并起草 · "+focus.label} onClick={()=>desk.ask(focus,"核对这件事的最新回复。如果仍需跟进，请起草一封邮件，暂不发送。")}>核对并起草</button>
    {!agenda.paused&&<select aria-label={"调整优先级 "+task.text} disabled={!!desk.personal.busy} value={m?.mark||"reset_rank"} onChange={e=>void change(e.target.value)}>
      <option value="reset_rank">自动排序</option><option value="pin">置顶</option><option value="lower">降低优先级</option>
    </select>}
  </div>;
}

// The persisted brief is plain text. Only split unambiguous project headings and
// action markers, keeping every original date, qualification and project name.
export function WeeklyDigest({text}:{text:string}) {
  const rows=text.split(/\r?\n/).map(line=>line.trim()).filter(Boolean);
  return <div className="weekly-digest">
    {rows.map((line,i)=>{
      const heading=line.match(/^(?:[-*•]\s*|\d+[.、]\s*)?(?:\*\*)?([^：:。\n]{1,35}?)(?:\*\*)?[：:](?!\d{2}(?:\s|$))(?:\*\*)?\s*(.+)$/);
      const content=heading?heading[2]:line;
      const next=content.search(/(?:^|[；;。]\s*)下一步/);
      const split=next<0 ? -1 : content.indexOf("下一步",next);
      return <section key={i}>
        {heading&&<h3>{heading[1]}</h3>}
        {split!==0&&<p>{split<0?content:content.slice(0,split).trim().replace(/[;；]$/,"")}</p>}
        {split>=0&&<p className="weekly-next"><b>下一步</b>{content.slice(split+3).replace(/^[：: ]+/,"")}</p>}
      </section>
    })}
  </div>
}

export function WorkBrief({agenda,open,projects,actions,weekly,onWeekly,children,checked,pending}:{
  checked?:string|null; pending?:number;
  agenda?:Agenda; open:(id:string)=>void; projects:number; actions:number;
  weekly:boolean; onWeekly:(weekly:boolean)=>void; children:React.ReactNode;
}) {
  const desk=useContext(Desk);
  const personal=desk?.personal;
  const change=async(action:string)=>{if(await personal?.change(action))desk?.refresh()};
  const waiting=Object.values(agenda?.meta??{}).filter(m=>m.waiting).length;
  const parts=new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",year:"numeric",month:"numeric",day:"numeric",weekday:"short"}).formatToParts(new Date());
  const date=(type:string)=>parts.find(p=>p.type===type)?.value;
  const [feed,setFeed]=useState<"news"|"stalled">();
  const news=agenda?.news??[], stalled=agenda?.stalled??[];
  const generated=agenda?.at||agenda?.previous_at;
  const showTime=(value:string)=>new Date(value).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",timeZone:"Asia/Shanghai",hour12:false});
  return <section className="work-brief" aria-label="今日工作摘要">
    <div className="work-brief-head">
      <div className="work-date" aria-hidden="true">
        <b>{date("weekday")}</b><strong>{date("day")}</strong><span>{date("month")}月 {date("year")}</span>
      </div>
      <div className="work-title">
        <h2>{weekly?"近七天进展":"今日工作"}</h2>
        {weekly?null:
          projects&&actions?<span>{projects} 个重点项目　·　{actions} 项优先任务</span>:
          projects?<span>{projects} 个项目建议跟进</span>:
          <span>{agenda?.paused?"已暂停个人分析":agenda?.summary?"暂无高优先级事项":"按待办日期列出跟进建议"}</span>}
      </div>
      <div className="work-brief-actions">
        {agenda?.week&&<button type="button" onClick={()=>onWeekly(!weekly)}><CalendarBlankIcon size={20}/>{weekly?"返回今日":"查看周报"}</button>}
        {personal&&agenda&&!agenda.paused&&<button type="button" disabled={!!personal.busy}
          title={agenda.at?"更新摘要 · 上次 "+agenda.at.slice(11,16):"更新摘要"} aria-label="更新摘要" onClick={()=>void change("brief")}>
          <ArrowsClockwiseIcon size={20}/>{(!agenda.week||personal.busy==="brief")&&(personal.busy==="brief"?"正在分析…":"更新摘要")}
        </button>}
      </div>
    </div>
    {(checked||generated||!!pending||agenda?.coverage)&&<div className="work-recent">
      {checked&&<time>收信检查 {showTime(checked)}</time>}
      {generated&&<time>摘要生成 {showTime(generated)}</time>}
      {!!pending&&<span>归属待核对 {pending} 封</span>}
      {agenda?.coverage && <span role="status" className={agenda.partial?"project-panel__warning":undefined}>{agenda.coverage}{agenda.partial && "。未覆盖项仍在待办中，可更新摘要重试。"}</span>}
      {!!agenda?.previous_at&&!agenda.paused&&<strong>资料已变化，摘要待更新</strong>}
    </div>}
    {personal?.error&&<p className="project-panel__warning" role="alert">{personal.error}</p>}
    {weekly&&agenda?.week?<WeeklyDigest text={agenda.week}/>:children}
    {agenda&&<>
      <div className="work-stats">
        <button type="button" aria-expanded={feed==="news"} disabled={!news.length} onClick={()=>setFeed(feed==="news"?undefined:"news")}>
          <EnvelopeSimpleIcon size={23}/>新增往来 <b>{news.length}</b><CaretRightIcon size={17}/></button>
        <button type="button" aria-expanded={feed==="stalled"} disabled={!stalled.length} onClick={()=>setFeed(feed==="stalled"?undefined:"stalled")}>
          <ClockIcon size={23}/>一周未更新 <b>{stalled.length}</b><CaretRightIcon size={17}/></button>
      </div>
      {feed==="news"&&!!news.length&&<section className="work-feed" aria-label="新增往来">
        {news.map(s=><button type="button" className="work-news" key={s.source} onClick={()=>open(s.source)}>
          <time>{s.at.slice(5,10)}</time><strong>{s.project}</strong><span>{s.text}</span>
        </button>)}
        {personal&&<button type="button" disabled={!!personal.busy} onClick={()=>void change("read_news")}>标为已查看</button>}
      </section>}
      {feed==="stalled"&&!!stalled.length&&<section className="work-feed"><strong>有未完成事项且七天没有新邮件</strong><ul>{stalled.map(s=><li key={s}>{s}</li>)}</ul></section>}
      {!weekly&&(agenda.summary||agenda.risk)&&<details className="work-notes">
        <summary><WarningCircleIcon size={18}/>今日摘要{agenda.risk?"与风险":""}{!!waiting&&" · 等待回复 "+waiting}{agenda.at&&<time>更新于 {agenda.at.slice(11,16)}</time>}<CaretRightIcon size={17}/></summary>
        {agenda.summary&&<p>{agenda.summary}</p>}
        {agenda.risk&&<ul>{agenda.risk.split(/[；\n]/).filter(Boolean).map((line,i)=><li key={i}>{line}</li>)}</ul>}
      </details>}
    </>}
  </section>
}
