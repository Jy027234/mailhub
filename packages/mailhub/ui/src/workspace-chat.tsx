import { useEffect, useRef, useState } from "react";
import type { ResumeScreeningChatMessage } from "./resume-screening.js";
import type { Period } from "./project-panel.js";
import type { TrackerTab } from "./discovery-report.js";
import "./workspace-chat.css";

export type WorkspaceView = "mailbox" | "outbox" | "screening" | "projects" | "organize" | "assistant";
export interface Conversation {
  id: string;
  title: string;
  view: WorkspaceView | null;
  count: number;
  hidden: number;
  updated_at: string;
  pinned: boolean;
  archived: boolean;
  isolated?: boolean;
  trial_available?: boolean;
  native_trial?: boolean;
}
export interface ChatSnapshot {
  messages: ResumeScreeningChatMessage[];
  conversation?: Conversation;
  view?: WorkspaceView;
  job_id?: string | null;
  outbox_id?: string | null;
  organize_id?: string | null;
  project_tab?: TrackerTab;
  project_code?: string | null;
  period?: Period;
}
export interface ThreadCommand {
  native_trial?: boolean;
  action: "new" | "clear" | "reveal" | "view" | "open" | "pin" | "archive" | "rename" | "delete";
  target?: string;
  view?: WorkspaceView;
  enabled?: boolean;
  title?: string;
}
export type Manage = (command: ThreadCommand) => Promise<boolean>;
export type SearchHistory = (query: string) => Promise<{items: Conversation[]}>;
const viewNames: Record<WorkspaceView,string> = {mailbox:"全部邮件",outbox:"草稿与发送", projects:"项目跟踪", screening:"简历筛选", organize:"快速整理",assistant:"我的助理"};
const paths = {
  plus:"M12 5v14M5 12h14",
  history:"M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5m4 0v5l3 2",
  clear:"m14 4 6 6L10 20H7l-5-5L14 4Zm-7 6 7 6m-4 4h11",
  back:"M20 12H4m7 7-7-7 7-7",
  down:"m6 9 6 6 6-6",
  dots:"M5 12h.2M12 12h.2M19 12h.2",
  search:"M16 16l5 5m-3-11a8 8 0 1 1-16 0 8 8 0 0 1 16 0Z",
  sort:"M3 5h18M3 12h10M3 19h6m9-10v11m-4-4 4 4 4-4",
  file:"M6 2h8l5 5v15H5V2h1m8 0v6h5M9 12h6m-6 4h6",
};

function Icon({name}: {name:keyof typeof paths}) {
  return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth={name==="dots"?3.4:1.8} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={paths[name]}/>
  </svg>;
}

interface NavigationProps {mailbox?:boolean; view: WorkspaceView; projects: boolean; organize:boolean; busy: boolean; go: (view: WorkspaceView) => void;}
export function WorkspaceNavigation({view,mailbox,projects,organize,busy,go}:NavigationProps) {
  const [open,setOpen]=useState(false);
  const anchor=useRef<HTMLDivElement>(null);
  const toggle=useRef<HTMLButtonElement>(null);
  useEffect(()=>{
    if(!open) return;
    const outside=(e:Event)=>{ if(!anchor.current?.contains(e.target as Node)) setOpen(false); };
    const esc=(e:KeyboardEvent)=>{ if(e.key==="Escape"){ setOpen(false); toggle.current?.focus(); } };
    document.addEventListener("pointerdown",outside);
    document.addEventListener("focusin",outside);
    document.addEventListener("keydown",esc);
    return ()=>{
      document.removeEventListener("pointerdown",outside);
      document.removeEventListener("focusin",outside);
      document.removeEventListener("keydown",esc);
    };
  },[open]);
  return <div className="resume-screening__view-toggle" role="group" aria-label="右侧工作区内容">
    <button type="button" disabled={busy} aria-pressed={view==="outbox"||view==="mailbox"} onClick={()=>go(mailbox?"mailbox":"outbox")}>邮件</button>
    {projects && <button type="button" disabled={busy} aria-pressed={view==="projects"} onClick={()=>go("projects")}>项目跟踪</button>}
    <div className="workspace-more" ref={anchor}>
      <button type="button" ref={toggle} disabled={busy} aria-expanded={open} aria-pressed={view==="screening"||view==="organize"}
        onClick={()=>setOpen(!open)} onKeyDown={e=>{if(e.key==="ArrowDown"){
          e.preventDefault();setOpen(true);requestAnimationFrame(()=>anchor.current?.querySelector<HTMLButtonElement>(".workspace-more__list button")?.focus());
        }}}>更多<Icon name="down"/></button>
      {open && <div className="workspace-more__list" role="group" aria-label="更多工具">
        {organize && <button type="button" aria-pressed={view==="organize"} disabled={busy} onClick={()=>{
          setOpen(false);toggle.current?.focus();go("organize");
        }}><Icon name="sort"/>快速整理{view==="organize" && <span aria-hidden="true">✓</span>}</button>}
        <button type="button" aria-pressed={view==="screening"} disabled={busy} onClick={()=>{
          setOpen(false);toggle.current?.focus();go("screening");
        }}><Icon name="file"/>简历筛选{view==="screening" && <span aria-hidden="true">✓</span>}</button>
      </div>}
    </div>
  </div>;
}

interface ToolsProps {
  thread: Conversation; view: WorkspaceView; busy:boolean; manage:Manage;
  showHistory:()=>void;
}
export function ConversationTools({thread,view,busy,manage,showHistory}:ToolsProps) {
  return <div className="thread-tools" aria-label="对话操作" role="group">
    <button type="button" disabled={busy} onClick={()=>void manage({action:"new",view})}
      title="开始独立对话，原对话保存在历史中"><Icon name="plus"/>新对话</button>
    <button type="button" disabled={busy} onClick={showHistory} aria-label="历史对话"><Icon name="history"/>历史对话</button>
    <button type="button" disabled={busy || thread.count===thread.hidden}
      onClick={()=>void manage({action:"clear"})} aria-label="清屏" title="清屏，保留上下文和历史"><Icon name="clear"/></button>
  </div>;
}

interface HistoryProps {
  trialAvailable?: boolean;
  active:string;
  busy:boolean;
  manage:Manage;
  search:SearchHistory;
  close:()=>void;
  onError:(error:unknown)=>void;
}
export function ConversationHistory({active,busy,manage,search,close,onError,trialAvailable}:HistoryProps) {
  const [query,setQuery]=useState("");
  const [archived,setArchived]=useState(false);
  const [version,bump]=useState(0);
  const [loading,setLoading]=useState(true);
  const [failed,setFailed]=useState(false);
  const [items,setItems]=useState<Conversation[]>([]);
  const [selected,choose]=useState("");
  const [mode,setMode]=useState<"options"|"delete"|"rename">("options");
  const [title,setTitle]=useState("");
  const searchRef=useRef<HTMLInputElement>(null);
  useEffect(()=>{
    let valid=true;
    setLoading(true);
    setFailed(false);
    const timer=window.setTimeout(()=>{
      void search(query.trim()).then(r=>{if(valid)setItems(r.items);}).catch((e:unknown)=>{
        if(valid){setFailed(true);onError(e);}
      }).finally(()=>{if(valid)setLoading(false);});
    },query?200:0);
    return ()=>{valid=false;window.clearTimeout(timer);};
  },[query,version,search,onError]);
  async function change(cmd:ThreadCommand){
    if(!await manage(cmd)) return;
    if(cmd.action==="open"){close();return;}
    choose("");bump(n=>n+1);
  }
  const shown=items.filter(x=>x.archived===archived);
  return <div className="thread-history" onKeyDown={e=>{
    if(e.key!=="Escape"||busy)return;
    if(selected){choose("");searchRef.current?.focus();}else close();
  }}>
    <div className="thread-history__head">
      <button type="button" onClick={close} disabled={busy} aria-label="返回对话"><Icon name="back"/></button>
      <h2 id="resume-screening-chat-heading">历史对话</h2>
    </div>
    {trialAvailable && <button type="button" className="thread-trial" disabled={busy}
      onClick={()=>void manage({action:"new",view:"projects",native_trial:true})}>
      <Icon name="plus"/>新建试用对话</button>}
    <label className="thread-search"><Icon name="search"/><input type="search" ref={searchRef}
      aria-label="搜索历史对话" placeholder="搜索标题或对话内容" autoFocus maxLength={140} value={query}
      onChange={e=>{setQuery(e.target.value);choose("");}}/></label>
    <div className="thread-history__filters">
      {[false,true].map(flag=><button type="button" key={String(flag)} aria-pressed={archived===flag}
        onClick={()=>{setArchived(flag);choose("");}}>{flag?"已归档":"最近对话"}</button>)}
    </div>
    <div className="thread-history__list">
      {loading ? <p role="status">正在读取对话…</p> : failed ?
        <p role="alert">暂时无法读取历史。<button type="button" onClick={()=>bump(v=>v+1)}>重试</button></p> :
        !shown.length ? <p role="status">{query?"没有匹配的对话":archived?"暂无已归档对话":"暂无历史对话"}</p> :
        shown.map(item=><article key={item.id} className={active===item.id?"is-current":""}>
          <div className="thread-row">
            <button type="button" disabled={busy} className="thread-row__open" onClick={()=>void change({action:"open",target:item.id})}>
              <strong>{item.title}</strong>
              <span>{item.pinned && "置顶 · "}{item.id===active && "当前 · "}{item.view && viewNames[item.view]+" · "}{item.count} 条 · {new Date(item.updated_at).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false})}</span>
            </button>
            <button type="button" disabled={busy} aria-label={"管理对话 "+item.title} aria-expanded={selected===item.id}
              onClick={()=>{choose(selected===item.id?"":item.id);setMode("options");setTitle(item.title);}}><Icon name="dots"/></button>
          </div>
          {selected===item.id && <div className="thread-row__actions">
            {mode==="rename" ? <form onSubmit={e=>{e.preventDefault();void change({action:"rename",target:item.id,title:title.trim()});}}>
              <input autoFocus aria-label="对话标题" value={title} maxLength={72} onChange={e=>setTitle(e.target.value)}/>
              <button type="submit" disabled={busy || !title.trim()}>保存</button>
              <button type="button" disabled={busy} onClick={()=>choose("")}>取消</button>
            </form> : mode==="delete" ? <>
              <p>删除后无法恢复这段对话。邮件、项目和筛选结果会保留。</p>
              <button type="button" disabled={busy} onClick={()=>choose("")}>取消</button>
              <button type="button" className="danger" disabled={busy} onClick={()=>void change({action:"delete",target:item.id})}>确认删除</button>
            </> : <>
              <button type="button" disabled={busy} onClick={()=>setMode("rename")}>重命名</button>
              <button type="button" disabled={busy} onClick={()=>void change({action:"pin",target:item.id,enabled:!item.pinned})}>{item.pinned?"取消置顶":"置顶"}</button>
              <button type="button" disabled={busy} onClick={()=>void change({action:"archive",target:item.id,enabled:!item.archived})}>{item.archived?"取消归档":"归档"}</button>
              <button type="button" className="danger" disabled={busy} onClick={()=>setMode("delete")}>删除</button>
            </>}
          </div>}
        </article>)}
    </div>
  </div>;
}
