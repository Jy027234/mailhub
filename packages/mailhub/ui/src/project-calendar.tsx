import { isHosted } from "./hosted-account.js";
import { FlagIcon } from "@phosphor-icons/react/dist/csr/Flag";
import {Plan,TaskTools} from "./workday.js";
import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { ArrowUpRightIcon } from "@phosphor-icons/react/dist/csr/ArrowUpRight";
import { CaretDownIcon } from "@phosphor-icons/react/dist/csr/CaretDown";
import { CaretLeftIcon } from "@phosphor-icons/react/dist/csr/CaretLeft";
import { CaretRightIcon } from "@phosphor-icons/react/dist/csr/CaretRight";
import { CaretUpIcon } from "@phosphor-icons/react/dist/csr/CaretUp";
import { EnvelopeSimpleIcon } from "@phosphor-icons/react/dist/csr/EnvelopeSimple";
import { PlusIcon } from "@phosphor-icons/react/dist/csr/Plus";
import type { CalendarEvent, Discovery, Save, Source, Task } from "./discovery-report.js";
import "./project-calendar.css";

interface Controls { save: Save; busy: boolean; open: (id: string) => void; }
const todayInShanghai = () => new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(new Date());

interface CalendarEntry { id: string; title: string; start: Date | string; alarm?: boolean }
const utcDateTime = (value: Date) => value.toISOString().replace(/[-:]/g, "").split(".")[0] + "Z";

// Reject placeholders and dates that JavaScript would silently roll into another month.
export function validCalendarDay(value: unknown): value is string {
  if (typeof value !== "string" || !/^(?!0000)\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(value + "T00:00:00Z");
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value;
}

// RFC 5545 counts UTF-8 octets, including the leading space on continuation lines.
const encoder = new TextEncoder();
function foldLine(line: string) {
  if (encoder.encode(line).length <= 75) return line;
  let size = 0;
  let result = "";
  for (const char of line) {
    const bytes = encoder.encode(char).length;
    if (size + bytes > 75) {
      result += "\r\n ";
      size = 1;
    }
    result += char;
    size += bytes;
  }
  return result;
}

export function calendarDownload(entries: CalendarEntry[]) {
  const stamp = utcDateTime(new Date());
  const lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//MailHub//Frontdesk//ZH"];
  for (const { id, title, start, alarm } of entries) {
    const summary = title.replace(/\\/g, "\\\\").replace(/\r\n?|\n/g, "\\n")
      .replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "").replace(/[,;]/g, "\\$&");
    lines.push("BEGIN:VEVENT", "UID:" + id + "@mailhub.local", "DTSTAMP:" + stamp,
      typeof start === "string" ? "DTSTART;VALUE=DATE:" + start.replaceAll("-", "") : "DTSTART:" + utcDateTime(start),
      "SUMMARY:" + summary);
    if (alarm) lines.push("DURATION:PT30M", "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:" + summary,
      "TRIGGER:-PT15M", "END:VALARM");
    lines.push("END:VEVENT");
  }
  lines.push("END:VCALENDAR", "");
  return "data:text/calendar;charset=utf-8," + encodeURIComponent(lines.map(foldLine).join("\r\n"));
}

export function PriorityBadge() {
  return <span className="project-priority"><FlagIcon weight="fill" size={16} aria-hidden="true"/>高优先级</span>;
}

export function TaskLine({task, name, priority, open, save, busy,compact,hideName}: Controls & {task: Task; name?: string; priority: boolean; compact?:boolean;hideName?:boolean}) {
  const overdue = !task.done && task.due && task.due < todayInShanghai();
  const {agenda}=useContext(Plan);
  const [editing,toggle]=useState(false);
  const meta=agenda?.meta[task.id];
  return <div className={"tracker-task" + (task.done ? " is-done" : "") + (compact?" compact":"")}>
    <input type="checkbox" checked={task.done} disabled={busy} aria-label={"完成 "+task.text}
      onChange={e => void save("task",{id:task.id, done:e.target.checked, due:task.due})}/>
    <div>
      {name && !hideName && <strong>{name}</strong>}
      <div>{priority && <PriorityBadge/>}{task.text}</div>
      {compact && <div className="task-line-meta">
        {meta?.mine && <span>我负责的项目</span>}
        {meta?.waiting && <span>等待回复</span>}
        <span className={overdue?"is-due":""}>{task.done?"已完成":task.due?(task.estimated?"预计 ":overdue?"逾期 ":"到期 ")+task.due:"未排期"}</span>
        <button type="button" onClick={()=>open(task.source)} aria-label={"查看原件 · "+task.text}>查看原件 ↗</button>
        <button type="button" aria-label={"管理待办 · "+task.text} aria-expanded={editing} onClick={()=>toggle(!editing)}>{editing?"收起":"管理"}</button>
      </div>}
      {(!compact||editing) && <><div className="tracker-task__controls">
        <span className={overdue ? "is-due" : ""}>{task.done ? "已完成" : task.estimated ? "预计到期" : task.due ? "到期" : "设置日期"}</span>
        <input type="date" aria-label={"日期 "+task.text} disabled={busy || task.done} value={task.due ?? ""}
          onChange={e => {if (e.target.validity.valid) void save("task",{id:task.id,done:task.done,due:e.target.value || null});}}/>
        {overdue && <span className="is-due">日期已过，待核实</span>}
        {!compact && <button type="button" aria-label={"查看原件 · "+task.text} onClick={() => open(task.source)}>查看原件 ↗</button>}
        {task.date_source && task.date_source !== task.source && <button type="button" onClick={() => open(task.date_source!)}>日期依据 ↗</button>}
        {task.closed_by && <button type="button" onClick={() => open(task.closed_by!)}>完成依据 ↗</button>}
      </div>
      <TaskTools task={task} name={name}/></>}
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

interface Preview {
  revision: string;
  rows: {action: "新增" | "更新" | "跳过"; title:string; before?:string; day?:string; clock?:string; reason?:string}[];
}
export type PreviewCalendar = (text:string) => Promise<Preview>;

function CalendarImport({preview, save, busy}: {preview: PreviewCalendar; save: Save; busy:boolean}) {
  const [plan, setPlan] = useState<(Preview & {text:string}) | null>(null);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const changes = plan?.rows.filter(row => !row.reason).length ?? 0;
  async function read(file: File) {
    setPlan(null);
    setNotice("");
    setError("");
    if (!file.size || file.size > 524288) return setError("请选择非空且不超过 512 KB 的 ICS 文件。");
    setReading(true);
    try {
      const text = new TextDecoder("utf-8", {fatal:true}).decode(await file.arrayBuffer());
      setPlan({...await preview(text), text});
    } catch (err) {
      setError(err instanceof Error && err.message === "unauthorized" ? "登录已过期，请重新登录。" :
        `无法预览。请检查${isHosted() ? "网络" : "本机"}连接，并选择包含 1 至 500 项日程的 UTF-8 ICS 2.0 文件。`);
    } finally {
      setReading(false);
    }
  }
  async function apply() {
    if (!plan || busy) return;
    if (await save("calendar-import", {text:plan.text, revision:plan.revision})) {
      setNotice(`已写入${isHosted() ? "工作台" : "本机"}日历 ` + changes + " 项，跳过 " + (plan.rows.length - changes) + " 项。");
      setPlan(null);
    } else setError("请重新选择文件并核对最新预览。");
  }
  return <details className="calendar-import">
    <summary>导入或更新日程（ICS）</summary>
    <p>仅在{isHosted() ? "工作台" : "本机"}按 UID 同步名称和开始时间，不启用到时提醒，保留{isHosted() ? "工作台" : "本地"}编辑和删除记录。支持全天、UTC 和 Asia/Shanghai 整分钟日程，跳过重复日程。不会删除文件中缺少的日程。</p>
    <input type="file" aria-label="选择 ICS 文件" accept=".ics,text/calendar" disabled={busy || reading}
      onChange={e=>{const file=e.target.files?.[0]; e.target.value=""; if(file) void read(file);}}/>
    {reading && <p role="status">正在预览…</p>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{error}</p>}
    {plan && <div>
      <ol>{plan.rows.map((row,i)=><li key={i}>
        <b>{row.action}</b> · {row.before && <del>{row.before} </del>}
        {row.day && row.day + " " + (row.clock || "全天") + " "}{row.title}{row.reason && " · " + row.reason}
      </li>)}</ol>
      <button type="button" className="calendar-add" disabled={busy || !changes || !!error} onClick={()=>void apply()}>确认写入 {changes} 项</button>
      <button type="button" disabled={busy} onClick={()=>{setPlan(null);setError("");}}>取消导入</button>
    </div>}
  </details>;
}

interface Props extends Controls { previewCalendar?:PreviewCalendar; selectedDay?:string; setDay:(day:string)=>void; report?: Discovery; tasks: {name:string; t:Task; priority:boolean}[]; }

function CalendarMail({source, open}: {source: Source; open: Controls["open"]}) {
  const [expanded, setExpanded] = useState(false);
  const time = source.date.slice(6);
  const title = source.subject?.trim() || "无主题";
  const summary = source.progress?.trim() || source.label;
  const chars = Array.from(summary || "");
  const long = chars.length > 54;
  const Caret = expanded ? CaretUpIcon : CaretDownIcon;
  return <li className="calendar-mail">
    <time dateTime={source.at || time}>{time}</time>
    <div>
      <h5>{title}</h5>
      {summary && summary !== title && <p>
        {long && !expanded ? chars.slice(0, 54).join("") + "…" : summary}
        {long && <button type="button" aria-expanded={expanded} onClick={()=>setExpanded(!expanded)}>
          {expanded ? "收起" : "展开全文"}<Caret aria-hidden size={14}/>
        </button>}
      </p>}
    </div>
    <button type="button" aria-label={"查看原件 · "+time+" "+title} onClick={()=>open(source.id)}>
      查看原件<ArrowUpRightIcon aria-hidden size={15}/>
    </button>
  </li>;
}

export function ProjectCalendar({report,tasks,open,busy,save,selectedDay,setDay:select,previewCalendar}:Props) {
  const today = todayInShanghai();
  const day=validCalendarDay(selectedDay) ? selectedDay : today;
  const [draft,setDraft] = useState<CalendarEvent|null>(null);
  const [agenda,setAgenda] = useState(false);
  const editor = useRef<HTMLFormElement>(null);
  const selected = useRef<HTMLButtonElement>(null);
  const editing = !!draft;
  const restore = useRef(false);
  useEffect(() => {
    if (editing) {
      restore.current = true;
      editor.current?.scrollIntoView?.({block:"nearest"});
    } else if (restore.current) {
      restore.current = false;
      selected.current?.focus({preventScroll:true});
      selected.current?.scrollIntoView?.({block:"nearest"});
    }
  }, [editing]);
  const [confirmRemove,confirm] = useState(false);
  const [year,month] = day.split("-").map(Number);
  const mailCounts = new Map<string, number>();
  const mailGroups = (report?.groups ?? []).map(group=>{
    const sources = group.sources.filter(source=>{
      const date = source.at?.slice(0,10) || group.latest.slice(0,5)+source.date.slice(0,5);
      mailCounts.set(date, (mailCounts.get(date) ?? 0) + 1);
      return date === day;
    }).sort((a,b)=>a.date.localeCompare(b.date));
    return {group, sources};
  }).filter(item=>item.sources.length).sort((a,b)=>a.sources[0].date.localeCompare(b.sources[0].date));
  const events = [...(report?.events ?? [])].sort((a,b)=>a.clock.localeCompare(b.clock));
  const slot = (e: CalendarEvent) => e.day + "T" + e.clock;
  const counts = new Map<string, number>();
  for (const event of events) counts.set(slot(event), (counts.get(slot(event)) ?? 0) + 1);
  const conflicts = (e: CalendarEvent) => (counts.get(slot(e)) ?? 0) > 1;
  const clashes = draft ? events.filter(e => e.id !== draft.id && slot(e) === slot(draft)) : [];
  const download = useMemo(() => {
    const saved: CalendarEntry[] = [];
    let skipped = 0;
    for (const e of report?.events ?? []) {
      if (!e.id) continue;
      if (!validCalendarDay(e.day) || (e.clock !== "" && !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(e.clock))) {
        skipped++;
        continue;
      }
      saved.push({id: e.id, title: e.title, start: e.clock ? new Date(e.day + "T" + e.clock + ":00+08:00") : e.day});
    }
    return {count: saved.length, skipped, href: saved.length ? calendarDownload(saved) : null};
  }, [report?.events]);
  const dated = tasks.filter(({t})=>t.due && !t.done);
  const schedule = events.filter(e=>e.day===day);
  const channel = report?.calendar_channel;
  const delivery = channel ? channel + " · 仅发送数量" : channel === "" ? `仅在${isHosted() ? "工作台" : "本机"}记录，不外发` : `未启用机器人时仅在${isHosted() ? "工作台" : "本机"}记录`;
  const status = (event: CalendarEvent) => {
    if (!event.remind) return "仅日程";
    const receipt = event.id && report?.calendar_receipts?.[event.id];
    if (!receipt) return "到时提醒 · " + delivery;
    return [receipt.channel, receipt.at, receipt.result, receipt.retry && receipt.retry + " 重试"].filter(Boolean).join(" · ");
  };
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
  ].filter(x=>x.date>=today && x.date<until && validCalendarDay(x.date)).sort((a,b)=>a.date.localeCompare(b.date));
  return <section className="project-calendar" aria-label="项目日历">
    <header>
      <h2>{year} 年 {month} 月</h2>
      <div className="project-calendar__nav">
        <button type="button" aria-pressed={!agenda} onClick={()=>setAgenda(false)}>月历</button>
        <button type="button" aria-pressed={agenda} onClick={()=>setAgenda(true)}>议程</button>
        <button type="button" aria-label="上个月" onClick={()=>changeMonth(-1)}><CaretLeftIcon aria-hidden/></button>
        <button type="button" onClick={()=>select(today)}>今天</button>
        <button type="button" aria-label="下个月" onClick={()=>changeMonth(1)}><CaretRightIcon aria-hidden/></button>
      </div>
    </header>
    <div className="project-calendar__legend">
      <span>北京时间</span><span>待办 · ! 含高优先级</span><span>日程</span><span>邮件</span>
      {download.href && <a href={download.href} download="MailHub-calendar.ics">
        {download.skipped ? "导出有效日程" : "导出全部日程"}（{download.count} 项，ICS）
      </a>}
      {download.skipped > 0 && <span role="status">{download.skipped} 项日程的日期或时间无效，未导出。</span>}
    </div>
    {previewCalendar && <CalendarImport preview={previewCalendar} save={save} busy={busy || !!draft}/>}
    <div className="project-calendar__layout">
      <div className={agenda?"project-calendar__agenda":"project-calendar__grid"} role="group" aria-label={agenda?"本月议程":"月历日期"}>
        {!agenda && Array.from("一二三四五六日").map(d=><span key={d}>周{d}</span>)}
        {daysOfMonth(day).map(d=>{
          const m = mailCounts.get(d) ?? 0;
          const t = dated.filter(x=>x.t.due===d);
          const e = events.filter(x=>x.day===d);
          const hasPriority = t.some(item=>item.priority);
          const clash = e.some(conflicts);
          if (agenda && d !== day && (!d.startsWith(day.slice(0,7)) || !(m || t.length || e.length))) return null;
          const text = [hasPriority && "高优先级",t.length && t.length+" 项待办",e.length && e.length+" 项日程",clash && "时间冲突",m && m+" 封邮件"].filter(Boolean).join("，");
          const accessible = agenda ? [d,text,...e.map(x=>(x.clock||"全天")+" "+x.title+(x.remind?" 提醒":"")),...t.map(x=>x.t.text)].join(" ") : d+" "+text;
          return <button type="button" key={d} ref={day===d?selected:null} aria-pressed={day===d} aria-label={accessible}
            aria-current={d===today ? "date" : undefined} onClick={()=>select(d)}
            className={d.slice(0,7)===day.slice(0,7)?"":"other-month"}>
            <strong>{agenda ? d.slice(5).replace("-","/") : Number(d.slice(8))}</strong>
            {agenda ? <span>
              <small>{text || "当天暂无安排"}</small>
              {e.map(event=><span key={event.id}>{event.clock || "全天"} · {event.title}{event.remind && " · 提醒"}</span>)}
              {t.map(({t:task})=><span key={task.id}>待办 · {task.text}</span>)}
            </span> : <span className="project-calendar__dots" aria-hidden="true">
              {!!t.length && <i className={hasPriority ? "has-priority" : "has-task"}>{hasPriority && "!"}{t.length}</i>}
              {!!e.length && <i className={clash ? "has-conflict" : "has-event"}>{clash && "!"}{e.length}</i>}
              {!!m && <i className="has-mail">{m}</i>}
            </span>}
          </button>;
        })}
      </div>
      <aside>
        <header><h3>{month} 月 {Number(day.slice(8))} 日{day===today && " · 今天"}</h3>
          <button type="button" className="calendar-add" disabled={!!draft} onClick={()=>{confirm(false);setDraft({day,title:"",clock:""});}}><PlusIcon aria-hidden/> 新建日程</button>
        </header>
        {draft && <form ref={editor} aria-label="日程编辑" className="calendar-editor" onKeyDown={e=>{if(e.key==="Escape"&&!busy)setDraft(null);}} onSubmit={e=>{e.preventDefault();void submit();}}>
          <label>日程名称<input autoFocus required maxLength={100} value={draft.title} onChange={e=>setDraft({...draft,title:e.target.value})}/></label>
          <label>日期<input required type="date" min="1900-01-01" max="9999-12-31" value={draft.day} onChange={e=>setDraft({...draft,day:e.target.value})}/></label>
          <label>时间（留空为全天）<input type="time" required={draft.remind} value={draft.clock} onChange={e=>setDraft({...draft,clock:e.target.value})}/></label>
          <label>提醒方式 <select value={draft.remind ? "on" : "off"} onChange={e=>setDraft({...draft,remind:e.target.value==="on"})}>
            <option value="off">仅创建日程</option>
            <option value="on">到时提醒</option>
          </select></label>
          {!!clashes.length && <small className="calendar-conflict" role="alert">
            时间冲突 · {draft.clock || "全天"} 已有「{clashes.map(e => e.title).join("」「")}」。可修改时间或继续保存。
          </small>}
          <small>{draft.remind ? `北京时间 ${draft.day} ${draft.clock || "请填写时间"} · ${delivery}。按当前邮箱的通知设置投递，停机期间的提醒将在服务恢复后补发。` : `仅保存在当前邮箱的${isHosted() ? "工作台" : "本机"}日历中。`}</small>
          <div>
            <button type="submit" disabled={busy || !draft.title.trim()}>保存</button>
            <button type="button" disabled={busy} onClick={()=>setDraft(null)}>取消</button>
            {draft.id && <button type="button" disabled={busy} onClick={()=>confirmRemove ? void submit(true) : confirm(true)}>{confirmRemove ? "确认删除" : "删除"}</button>}
          </div>
        </form>}
        {!draft && !mailGroups.length && !due.length && !schedule.length && <p className="tracker-empty">当天没有日程、待办或项目邮件。</p>}
        {schedule.map(e=><button type="button" key={e.id} className="calendar-item" disabled={!!draft} onClick={()=>{confirm(false);setDraft(e);}}>
          <strong>{e.clock || "全天"} · 编辑日程 {conflicts(e) && <span className="calendar-conflict">· 时间冲突</span>}</strong> {e.title}
          <br/><small>{status(e)}</small>
        </button>)}
        {due.map(({name,t,priority})=><TaskLine key={t.id} task={t} priority={priority} name={name} open={open} busy={busy} save={save}/>)}
        {mailGroups.map(({group,sources})=><section key={group.id || sources[0].id} className="calendar-mails">
          <header>
            <h4>{group.name}</h4>
            <span><EnvelopeSimpleIcon aria-hidden size={18}/>{sources.length} 封邮件</span>
          </header>
          <ol>{sources.map(source=><CalendarMail key={source.id} source={source} open={open}/>)}</ol>
        </section>)}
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
