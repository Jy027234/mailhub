import {TaskTools} from "./workday.js";
import { useState } from "react";
import type { CalendarEvent, Discovery, Save, Task } from "./discovery-report.js";
import "./project-calendar.css";

interface Controls { save: Save; busy: boolean; open: (id: string) => void; }
const todayInShanghai = () => new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(new Date());

export function PriorityBadge() {
  return <span className="project-priority">高优先级</span>;
}

export function TaskLine({task, name, priority, open, save, busy}: Controls & {task: Task; name?: string; priority: boolean}) {
  const overdue = !task.done && task.due && task.due < todayInShanghai();
  return <div className={"tracker-task" + (task.done ? " is-done" : "")}>
    <input type="checkbox" checked={task.done} disabled={busy} aria-label={"完成 "+task.text}
      onChange={e => void save("task",{id:task.id, done:e.target.checked, due:task.due})}/>
    <div>
      {priority && <PriorityBadge/>}{name && <strong>{name}</strong>}
      <div>{task.text}</div>
      <div className="tracker-task__controls">
        <span className={overdue ? "is-due" : ""}>{task.done ? "已完成" : task.estimated ? "预计到期" : task.due ? "到期" : "设置日期"}</span>
        <input type="date" aria-label={"日期 "+task.text} disabled={busy || task.done} value={task.due ?? ""}
          onChange={e => {if (e.target.validity.valid) void save("task",{id:task.id,done:task.done,due:e.target.value || null});}}/>
        {overdue && <span className="is-due">日期已过，待核实</span>}
        <button type="button" aria-label={"查看原件 · "+task.text} onClick={() => open(task.source)}>查看原件 ↗</button>
        {task.date_source && task.date_source !== task.source && <button type="button" onClick={() => open(task.date_source!)}>日期依据 ↗</button>}
        {task.closed_by && <button type="button" onClick={() => open(task.closed_by!)}>完成依据 ↗</button>}
      </div>
      <TaskTools task={task} name={name}/>
    </div>
  </div>;
}


function daysOfMonth(day:string) {
  const [year, month] = day.split("-").map(Number);
  const first = new Date(Date.UTC(year,month-1,1));
  const offset = (first.getUTCDay()+6)%7;
  const length = new Date(Date.UTC(year,month,0)).getUTCDate();
  return Array.from({length:Math.ceil((offset+length)/7)*7},(_,i) =>
    new Date(Date.UTC(year,month-1,1-offset+i)).toISOString().slice(0,10));
}

interface Props extends Controls { selectedDay?:string; setDay:(day:string)=>void; report?: Discovery; tasks: {name:string; t:Task; priority:boolean}[]; }

export function ProjectCalendar({report,tasks,open,busy,save,selectedDay,setDay:select}:Props) {
  const today = todayInShanghai();
  const day=selectedDay??today;
  const [draft,setDraft] = useState<CalendarEvent|null>(null);
  const [confirmRemove,confirm] = useState(false);
  const [year,month] = day.split("-").map(Number);
  const mail = (report?.groups ?? []).flatMap(g=>g.sources.map(s=>({name:g.name,s,
    day:s.at?.slice(0,10) || g.latest.slice(0,5)+s.date.slice(0,5)})));
  const events = [...(report?.events ?? [])].sort((a,b)=>a.clock.localeCompare(b.clock));
  const dated = tasks.filter(({t})=>t.due && !t.done);
  const byDate = mail.filter(x=>x.day===day).sort((a,b)=>a.s.date.localeCompare(b.s.date));
  const schedule = events.filter(e=>e.day===day);
  const due = dated.filter(({t})=>t.due===day);
  const changeMonth = (step:number) => select(new Date(Date.UTC(year,month-1+step,1)).toISOString().slice(0,10));
  async function submit(remove=false) {
    if (!draft || busy || !draft.title.trim()) return;
    if (await save("event",{...draft,title:draft.title.trim(),remove})) {
      select(draft.day);
      setDraft(null);
      confirm(false);
    }
  }
  const until = new Date(Date.parse(today)+30*86400000).toISOString().slice(0,10);
  const upcoming = [
    ...dated.map(({t,name})=>({date:t.due!,text:(t.estimated?"预计 · ":"待办 · ")+name})),
    ...events.map(e=>({date:e.day,text:(e.clock || "全天")+" · "+e.title})),
  ].filter(x=>x.date>=today && x.date<until).sort((a,b)=>a.date.localeCompare(b.date));
  return <section className="project-calendar" aria-label="项目日历">
    <header>
      <h2>{year} 年 {month} 月</h2>
      <div className="project-calendar__nav">
        <button type="button" aria-label="上个月" onClick={()=>changeMonth(-1)}>‹</button>
        <button type="button" onClick={()=>select(today)}>今天</button>
        <button type="button" aria-label="下个月" onClick={()=>changeMonth(1)}>›</button>
      </div>
    </header>
    <div className="project-calendar__legend"><span>北京时间</span><span>待办 · ! 含高优先级</span><span>日程</span><span>邮件</span></div>
    <div className="project-calendar__layout">
      <div className="project-calendar__grid">
        {Array.from("一二三四五六日").map(d=><span key={d}>周{d}</span>)}
        {daysOfMonth(day).map(d=>{
          const m = mail.filter(x=>x.day===d).length;
          const t = dated.filter(x=>x.t.due===d);
          const e = events.filter(x=>x.day===d);
          const hasPriority = t.some(item=>item.priority);
          const text = [hasPriority && "高优先级",t.length && t.length+" 项待办",e.length && e.length+" 项日程",m && m+" 封邮件"].filter(Boolean).join("，");
          return <button type="button" key={d} aria-pressed={day===d} aria-label={d+" "+text}
            aria-current={d===today ? "date" : undefined} onClick={()=>select(d)}
            className={d.slice(0,7)===day.slice(0,7)?"":"other-month"}>
            <strong>{Number(d.slice(8))}</strong>
            <span className="project-calendar__dots">
              {!!t.length && <i className={hasPriority ? "has-priority" : "has-task"}>{hasPriority && "!"}{t.length}</i>}
              {!!e.length && <i className="has-event">{e.length}</i>}
              {!!m && <i className="has-mail">{m}</i>}
            </span>
          </button>;
        })}
      </div>
      <aside>
        <header><h3>{month} 月 {Number(day.slice(8))} 日{day===today && " · 今天"}</h3>
          <button type="button" className="calendar-add" disabled={!!draft} onClick={()=>{confirm(false);setDraft({day,title:"",clock:""});}}>＋ 新建日程</button>
        </header>
        {draft && <form className="calendar-editor" onSubmit={e=>{e.preventDefault();void submit();}}>
          <label>日程名称<input autoFocus required maxLength={100} value={draft.title} onChange={e=>setDraft({...draft,title:e.target.value})}/></label>
          <label>日期<input required type="date" min="1900-01-01" max="9999-12-31" value={draft.day} onChange={e=>setDraft({...draft,day:e.target.value})}/></label>
          <label>时间（留空为全天）<input type="time" value={draft.clock} onChange={e=>setDraft({...draft,clock:e.target.value})}/></label>
          <small>仅保存在当前邮箱的本机日历中。</small>
          <div>
            <button type="submit" disabled={busy || !draft.title.trim()}>保存</button>
            <button type="button" disabled={busy} onClick={()=>setDraft(null)}>取消</button>
            {draft.id && <button type="button" disabled={busy} onClick={()=>confirmRemove ? void submit(true) : confirm(true)}>{confirmRemove ? "确认删除" : "删除"}</button>}
          </div>
        </form>}
        {!draft && !byDate.length && !due.length && !schedule.length && <p className="tracker-empty">当天没有日程、待办或项目邮件。</p>}
        {schedule.map(e=><button type="button" key={e.id} className="calendar-item" disabled={!!draft} onClick={()=>{confirm(false);setDraft(e);}}>
          <strong>{e.clock || "全天"} · 编辑日程</strong>{e.title}
        </button>)}
        {due.map(({name,t,priority})=><TaskLine key={t.id} task={t} priority={priority} name={name} open={open} busy={busy} save={save}/>)}
        {byDate.map(({name,s})=><button key={s.id} type="button" onClick={()=>open(s.id)} className="calendar-item">
          <strong>{s.date.slice(6)} · {name} ↗</strong>{s.progress || s.label || s.subject || "无主题"}
        </button>)}
      </aside>
    </div>
    {tasks.some(x=>!x.t.done&&!x.t.due)&&<details className="desk-unscheduled"><summary>未排期 · {tasks.filter(x=>!x.t.done&&!x.t.due).length} 项</summary>
      {tasks.filter(x=>!x.t.done&&!x.t.due).map(({name,t,priority})=><TaskLine key={t.id} task={t} priority={priority} name={name} open={open} busy={busy} save={save}/>)}
    </details>}
    <h3>接下来 30 天</h3>
    {upcoming.length ? upcoming.map((x,i)=><button key={i} type="button" className="calendar-item" onClick={()=>select(x.date)}>
        <strong>{x.date.slice(5,7)}/{x.date.slice(8)}</strong> {x.text}
      </button>) : <p className="project-panel__meta">暂无已安排日期的事项。</p>}
  </section>;
}
