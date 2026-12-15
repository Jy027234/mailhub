import {createContext, useContext, useState} from "react";
import type {usePersonal} from "./assistant-panel.js";
import type {Task} from "./discovery-report.js";
import "./workday.css";

export interface Focus {scope:string; group?:string; task?:string; source?:string; label:string}
export interface Agenda {
  summary?:string; week?:string; risk?:string; at?:string; paused:boolean;
  news:{project:string;source:string;at:string;text:string}[]; stalled:string[];
  meta:Record<string,{rank:number;high:boolean;reason:string;mark?:string;mine:boolean;waiting:boolean}>;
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
    <button type="button" onClick={()=>desk.ask(focus)}>交给 Frontdesk</button>
    <button type="button" onClick={()=>desk.ask(focus,"核对这件事的最新回复。如果仍需跟进，请起草一封邮件，暂不发送。")}>核对并起草</button>
    {!agenda.paused&&<select aria-label={"调整优先级 "+task.text} disabled={!!desk.personal.busy} value={m?.mark||"reset_rank"} onChange={e=>void change(e.target.value)}>
      <option value="reset_rank">自动排序</option><option value="pin">置顶</option><option value="lower">降低优先级</option>
    </select>}
  </div>;
}
export function WorkBrief({agenda,open}:{agenda:Agenda;open:(id:string)=>void}) {
  const desk=useContext(Desk);
  const [weekly,setWeekly]=useState(false);
  if(!desk) return null;
  const {personal}=desk;
  const change=async(action:string)=>{if(await personal.change(action))desk.refresh()};
  const waiting=Object.values(agenda.meta).filter(m=>m.waiting).length;
  return <section className="work-brief" aria-label="今日工作摘要">
    <div className="work-brief-head"><h2>{weekly?"近七天进展":"今日工作"}</h2>
      {agenda.week&&<button type="button" onClick={()=>setWeekly(!weekly)}>{weekly?"返回今日":"查看周报"}</button>}
      {!agenda.paused&&<button disabled={!!personal.busy} type="button" onClick={()=>void change("brief")}>{personal.busy==="brief"?"正在分析…":"更新摘要"}</button>}
    </div>
    <p>{weekly?agenda.week:agenda.summary||(agenda.paused?"已暂停个人分析":"摘要待更新，当前按日期列出建议。")}</p>
    {!weekly&&agenda.risk&&<p className="work-risk"><b>留意　</b>{agenda.risk}</p>}
    <div className="work-stats">
      {agenda.at&&<span>更新于 {agenda.at.slice(11,16)}</span>}
      {!!agenda.summary&&<span>等待回复 {waiting}</span>}
      <span>新增往来 {agenda.news.length}</span><span>一周未更新 {agenda.stalled.length}</span>
    </div>
    {!!agenda.news.length&&<details><summary>查看新增往来</summary>
      {agenda.news.map(s=><button type="button" className="work-news" key={s.source} onClick={()=>open(s.source)}>{s.at.slice(5,10)} · {s.project}　{s.text} ↗</button>)}
      <button type="button" disabled={!!personal.busy} onClick={()=>void change("read_news")}>标为已查看</button>
    </details>}
    {!!agenda.stalled.length&&<details><summary>有未完成事项且七天没有新邮件</summary>{agenda.stalled.join("、")}</details>}
    {personal.error&&<p role="alert">{personal.error}</p>}
  </section>
}
