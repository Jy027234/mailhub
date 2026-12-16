import { isHosted } from "./hosted-account.js";
import { ArrowClockwiseIcon } from "@phosphor-icons/react/dist/csr/ArrowClockwise";
import { CaretDownIcon } from "@phosphor-icons/react/dist/csr/CaretDown";
import { CaretRightIcon } from "@phosphor-icons/react/dist/csr/CaretRight";
import { MagnifyingGlassIcon } from "@phosphor-icons/react/dist/csr/MagnifyingGlass";
import { WarningIcon } from "@phosphor-icons/react/dist/csr/Warning";
import { useEffect, useRef, useState } from "react";
import type { WorkspaceRequest } from "./resume-screening.js";
import "./mailbox-panel.css";

interface Folder {
  ref: string;
  name: string;
  count: number;
  reported: number;
  historical?: number;
  status: "ready" | "loading" | "partial" | "failed";
}
interface Header {
  match?: string;
  id: string;
  folder: string;
  subject: string;
  name: string;
  address: string;
  date: string;
}
interface IndexStatus {
  running: boolean;
  local?: boolean;
  remote: boolean;
  indexed: number;
  outdated: number;
  files: number;
  inline?: number;
  partial: number;
  total?: number;
  done?: number;
  errors?: number;
  cancelled?: boolean;
}
interface Group {
  ref: string;
  label: string;
  latest: Header;
  count: number;
  ids: string[];
  items: Header[];
  member_page: number;
}
interface Listing {
  index?: IndexStatus;
  groups?: Group[];
  group_count?: number;
  folders: Folder[];
  items: Header[];
  loading: boolean;
  failed: boolean;
  total: number;
  matched: number;
  page: number;
  page_size: number;
}

function localDate(value: string) {
  if (!value) return "时间未知";
  const date = new Date(value);
  const now = new Date();
  if (date.toDateString() === now.toDateString()) {
    return date.toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit"});
  }
  return date.toLocaleDateString("zh-CN", {
    year: date.getFullYear() === now.getFullYear() ? undefined : "numeric",
    month: "2-digit", day: "2-digit",
  });
}

const modes = { time:"按时间", subject:"按主题", thread:"按会话", sender:"按发件人" };
const limit = 500;

type Flags = Record<string, {read:boolean;star:boolean}>;
const markLabels = {read:"标为已读", unread:"标为未读", star:"加星标", unstar:"取消星标"};
const moveReasons = {
  protected:"项目跟踪使用的收件箱、已发送及其他系统文件夹不允许移入或移出。",
  single:"移动时请只选择一封邮件。",
  unsupported:"服务器不支持直接移动邮件。",
  none:"没有可用的普通目标文件夹。跟踪和系统文件夹受保护。",
};
interface Grant {
  grant:string;
  folder:string;
  subject?:string;
  flags:Flags;
  targets:string[];
  blocked:keyof typeof moveReasons | "";
}
const managementErrors:Record<string,string> = {
  mail_execute_required: "当前平台账号没有邮箱管理权限，请联系组织管理员。",
  mailbox_single_folder:"请在同一个文件夹内选择邮件。",
  mailbox_management_denied:"当前审批策略不允许在工作台管理邮箱。",
  mailbox_inspection_failed:"无法核对服务器标记，请检查邮箱连接并刷新。",
  mailbox_grant_expired:"本次管理授权已失效，请重新开启。",
  mailbox_move_denied:"该文件夹受保护或已发生变化，无法移动。",
  mailbox_action_blocked:"未执行操作。请核对权限、原件和文件夹状态后刷新。",
  mailbox_confirmation_invalid:"移动确认已失效，请重新选择。",
  mail_selection_changed:"所选邮件已变化，请刷新后重新选择。",
  screening_account_changed:"邮箱已切换，请重新选择。",
  mailbox_refreshing:"正在刷新邮箱，请稍后重新选择。",
};

function Management({request, ids, folders, disabled, onUnauthorized, onFlags, onResult}:{
  request:WorkspaceRequest; ids:string[]; folders:Folder[]; disabled:boolean;
  onUnauthorized:()=>void; onFlags:(flags:Flags)=>void;
  onResult:(message:string, moved:boolean)=>void;
}) {
  const [expanded,setExpanded] = useState(false);
  const [access,setAccess] = useState<Grant>();
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const [target,setTarget] = useState("");
  const [confirmation,setConfirmation] = useState("");
  const current = useRef(true);
  const token = useRef("");
  function revoke(grant:string) {
    if (grant) void request("/mailbox/management/disable",{method:"POST",body:{grant}}).catch(()=>{});
  }
  useEffect(()=>{
    current.current=true;
    return ()=>{current.current=false;revoke(token.current)};
  },[]);
  function reset() {
    revoke(token.current);
    token.current="";
    setAccess(undefined);
    setTarget("");
    setConfirmation("");
    setExpanded(false);
  }
  useEffect(()=>{
    if (!access) return;
    const timer=window.setTimeout(()=>{reset();setError(managementErrors.mailbox_grant_expired)},300000);
    return ()=>window.clearTimeout(timer);
  },[access]);
  function fail(e:unknown, fallback:string) {
    const {status,code}=e as {status?:number;code?:string};
    if (status===401) onUnauthorized();
    else setError((code && managementErrors[code]) || fallback);
  }
  async function enable() {
    setBusy(true);
    setError("");
    try {
      const result=await request<Grant>("/mailbox/management/enable",{method:"POST",body:{ids,consent:true}});
      if (!current.current) return revoke(result.grant);
      token.current=result.grant;
      setAccess(result);
      onFlags(result.flags);
    } catch(e) {
      fail(e,"未能开启管理，请刷新后重试。");
    } finally {setBusy(false)}
  }
  async function apply(action:keyof typeof markLabels | "move") {
    if (!access || busy) return;
    const moving=action==="move";
    setBusy(true);
    setError("");
    try {
      const body={grant:access.grant,action,...(moving?{destination:target,confirmation}:{})};
      const result=await request<{confirmation?:string;status?:string}>("/mailbox/management/action",{method:"POST",body});
      if (moving && !confirmation && result.confirmation) return setConfirmation(result.confirmation);
      token.current="";
      reset();
      if (result.status!=="applied") {
        if (current.current) onFlags({});
        onResult("未能确认服务器结果，请先核对邮箱，系统不会自动重试。",false);
      } else if (moving) {
        onResult("已将 1 封邮件移至「"+folderName(target)+"」。",current.current);
      } else {
        const key=action==="read"||action==="unread"?"read":"star";
        if (current.current) onFlags(Object.fromEntries(Object.entries(access.flags).map(([id,flags])=>
          [id,{...flags,[key]:action==="read"||action==="star"}])));
        onResult("服务器已更新 "+ids.length+" 封邮件的"+(key==="read"?"阅读":"星标")+"状态。",false);
      }
    } catch(e) {
      reset();
      fail(e,moving && !confirmation ? "未能准备移动，请刷新后重试。" : "结果未确认，请先核对邮箱再决定是否重试。");
    } finally {setBusy(false)}
  }
  const folderName=(ref:string)=>folders.find(f=>f.ref===ref)?.name ?? ref;
  const flags=Object.values(access?.flags ?? {});
  const locked=busy||disabled;
  return <div className="mb-management">
    {!expanded ? <button type="button" disabled={disabled} onClick={()=>{setExpanded(true);setError("")}}>管理所选</button>
      : <>
        {!access ? <>
          <span>当前只读。开启后可修改同一文件夹内所选 {ids.length} 封邮件的服务器状态。授权限一次操作，5 分钟内有效。</span>
          <button type="button" disabled={locked} onClick={()=>void enable()}>开启邮箱管理</button>
        </> : confirmation ? <>
          <span>确认将邮件「{access.subject||"（无主题）"}」从「{folderName(access.folder)}」移动到「{folderName(target)}」？原件会加密保留在{isHosted() ? "服务端" : "本机"}，原文件夹中的邮件链接可能失效。</span>
          <button type="button" disabled={locked} onClick={()=>void apply("move")}>确认移动</button>
        </> : <>
          <span>服务器 · {folderName(access.folder)} · 未读 {flags.filter(f=>!f.read).length} 封 · 星标 {flags.filter(f=>f.star).length} 封</span>
          {(Object.keys(markLabels) as Array<keyof typeof markLabels>).map(key=>
            <button key={key} type="button" disabled={locked} onClick={()=>void apply(key)}>{markLabels[key]}</button>)}
          {access.blocked ? <span className="mb-hint">{moveReasons[access.blocked]}</span> : <>
            <select aria-label="移动目标文件夹" disabled={locked} value={target} onChange={e=>setTarget(e.target.value)}>
              <option value="">选择普通文件夹</option>
              {access.targets.map(ref=><option key={ref} value={ref}>{folderName(ref)}</option>)}
            </select>
            <button type="button" disabled={locked||!target} onClick={()=>void apply("move")}>移动到…</button>
            <span className="mb-hint">项目跟踪使用的收件箱、已发送及其他系统文件夹不作为移动目标。</span>
          </>}
        </>}
        <button type="button" disabled={busy} onClick={reset}>{access?"退出管理":"取消"}</button>
        {busy && <span role="status">{access?"正在核对操作…":"正在读取服务器标记…"}</span>}
      </>}
    {error && <span role="alert">{error}</span>}
  </div>;
}

export function MailboxPanel({request, open, onUnauthorized, selected, onSelection}: {
  selected: string[];
  onSelection: (ids: string[]) => void;
  request: WorkspaceRequest;
  open: (id: string) => void;
  onUnauthorized: () => void;
}) {
  const [data, setData] = useState<Listing>();
  const [folderFilter, setFolder] = useState("");
  const [text, setText] = useState("");
  const [search, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [mode, setMode] = useState<keyof typeof modes>("time");
  const [expanded, setExpanded] = useState("");
  const [memberPage, setMemberPage] = useState(1);
  const [review, setReview] = useState(false);
  const [overflow, setOverflow] = useState(false);
  const [flags,setFlags] = useState<Flags>({});
  const [feedback,setFeedback] = useState("");
  const selectedOnly = review && selected.length ? selected : undefined;
  const folder = review ? "" : folderFilter;
  const query = review ? "" : search;
  const chosen = new Set(selected);
  const [refresh, setRefresh] = useState(0);
  const [revision, setRevision] = useState(0);
  const [changing, setChanging] = useState(false);
  const [indexError, setIndexError] = useState(false);
  const refreshed = useRef(0);
  const [pending, setPending] = useState(true);
  const [error, setError] = useState(false);
  const top = useRef<HTMLDivElement>(null);
  const expandedRow = useRef<HTMLDivElement>(null);

  function reset() {
    setPage(1);
    setExpanded("");
    setMemberPage(1);
  }
  useEffect(() => {
    setOverflow(false);
    if (!selected.length) setReview(false);
  }, [selected]);

  useEffect(() => {
    if (text.trim() === search) return;
    const timer = window.setTimeout(() => {
      setQuery(text.trim());
      reset();
    }, 260);
    return () => window.clearTimeout(timer);
  }, [text, search]);

  useEffect(() => {
    let active = true;
    let timer: number;
    setPending(true);
    setError(false);
    async function load() {
      const force = refreshed.current !== refresh;
      refreshed.current = refresh;
      try {
        const result = await request<Listing>("/mailbox/list", {
          method: "POST", body: {folder, query, page, refresh: force, group_by: mode,
            expanded, member_page: memberPage, selected_only: selectedOnly},
        });
        if (!active) return;
        setData(result);
        setPending(false);
        timer = window.setTimeout(load, result.loading || result.index?.running ? 1500 : 60000);
        if (!result.loading && !result.failed) {
          if (folder && !result.folders.some(f => f.ref === folder)) setFolder("");
          if (result.page !== page) setPage(result.page);
        }
      } catch (e) {
        if (!active) return;
        if ((e as {status?:number}).status === 401) onUnauthorized();
        setError(true);
        setPending(false);
      }
    }
    void load();
    return () => { active = false; window.clearTimeout(timer); };
  }, [request, onUnauthorized, folder, query, page, refresh, revision, mode, expanded, memberPage, selectedOnly]);

  async function updateIndex(action: "start" | "cancel") {
    setChanging(true);
    setIndexError(false);
    try {
      await request<IndexStatus>("/mailbox/index/"+action, {method:"POST"});
      setRevision(n=>n+1);
    } catch (e) {
      if ((e as {status?:number}).status === 401) onUnauthorized();
      else setIndexError(true);
    } finally {
      setChanging(false);
    }
  }

  const folders = data?.folders ?? [];
  const scope = folders.filter(f => !folder || f.ref === folder);
  const failed = scope.filter(f => f.status === "failed");
  const partial = scope.filter(f => f.status === "partial");
  const history = scope.filter(f => (f.historical ?? 0) > f.reported && f.status !== "failed");
  const reported = scope.reduce((n,f) => n+f.reported, 0);
  const visible = scope.reduce((n,f) => n+f.count, 0);
  const loading = data?.loading || pending;
  const index = data?.index;
  const gap = !loading && !data?.failed && !failed.length ? Math.max(0, reported-visible) : 0;
  const showScope = !loading && !data?.failed && (gap>0 || partial.length>0 || history.length>0);
  const pages = data ? Math.ceil((mode==="time" ? data.matched : data.group_count ?? 0)/data.page_size) : 0;
  const pager = data && pages > 1 && <div className="mb-pager">
    <button type="button" aria-label="上一页邮件" disabled={pending || data.page <= 1} onClick={()=>go(data.page-1)}>‹</button>
    <span>{data.page} / {pages}</span>
    <button type="button" aria-label="下一页邮件" disabled={pending || data.page >= pages} onClick={()=>go(data.page+1)}>›</button>
  </div>;
  function go(next: number) {
    setExpanded("");
    setMemberPage(1);
    setPage(next);
    top.current?.scrollIntoView?.({block:"start"});
  }

  function checkbox(ids: string[], label: string) {
    const count = ids.filter(id=>chosen.has(id)).length;
    const all = !!ids.length && count===ids.length;
    return <label className="mb-check">
      <input type="checkbox" checked={all} aria-label={label} disabled={!ids.length || !!loading || data?.failed}
        ref={node=>{if (node) node.indeterminate = count>0 && !all}}
        onChange={()=>{
          const next = new Set(chosen);
          for (const id of ids) {
            if (all) next.delete(id);
            else next.add(id);
          }
          if (next.size>limit) return setOverflow(true);
          onSelection([...next]);
        }}/>
    </label>;
  }

  function mail(item: Header) {
    const sender = item.name || item.address || "未知发件人";
    const label = folders.find(f=>f.ref===item.folder)?.name;
    return <div key={item.id} className="mb-entry" data-selected={chosen.has(item.id)}>
      {checkbox([item.id], "选择邮件 "+sender+" "+(item.subject || "（无主题）"))}
      <button type="button" className="mb-row" aria-label={[sender,item.subject||"（无主题）",label,localDate(item.date),
        flags[item.id] ? (flags[item.id].read?"已读":"未读")+(flags[item.id].star?" 星标":"") : ""].join(" ").trim()} onClick={()=>open(item.id)}>
        <span className="mb-sender" title={item.address || sender}>{sender}</span>
        <span className="mb-subject" title={item.subject}>{item.subject || "（无主题）"}
          {flags[item.id] && <small>上次核对 · {flags[item.id].read?"已读":"未读"}{flags[item.id].star?" · ★ 星标":""}</small>}
          {item.match && <small>{item.match}</small>}
        </span>
        <span className="mb-folder">{label}</span>
        <time dateTime={item.date || undefined} title={item.date && new Date(item.date).toLocaleString("zh-CN")}>{localDate(item.date)}</time>
      </button>
    </div>;
  }

  function groupRow(group: Group) {
    const {ref, latest, count, ids, member_page: current} = group;
    const title = group.label || (mode==="sender" ? "未知发件人" : "（无主题）");
    const show = expanded===ref;
    const last = Math.ceil(count/data!.page_size);
    const picked = ids.filter(id=>chosen.has(id)).length;
    function goToMemberPage(next: number) {
      setMemberPage(next);
      expandedRow.current?.scrollIntoView?.({block:"start"});
    }
    return <div key={ref} ref={show ? expandedRow : null}>
      <div className="mb-entry" data-selected={picked===count}>
        {checkbox(ids,"选择整组 "+title)}
        <button type="button" className="mb-group" aria-expanded={show} onClick={()=>{
          setMemberPage(1);
          setExpanded(show ? "" : ref);
        }}>
          {show ? <CaretDownIcon aria-hidden="true"/> : <CaretRightIcon aria-hidden="true"/>}
          <span className="mb-description">
            <strong title={title}>{title}</strong>
            <span>{mode==="sender" ? latest.name || latest.subject : latest.name || latest.address || "未知发件人"}</span>
          </span>
          <span>{picked ? "已选 "+picked+" / " : ""}{count} 封</span>
          <time>{localDate(latest.date)}</time>
        </button>
      </div>
      {count>limit && <p className="mb-warning">超过 {limit} 封，无法整组选取。请展开后逐封选择或缩小搜索范围。</p>}
      {show && <div className="mb-members">
        {group.items.map(mail)}
        {last>1 && <div className="mb-foot"><div className="mb-pager">
          <button type="button" aria-label="组内上一页" disabled={pending || current===1} onClick={()=>goToMemberPage(current-1)}>‹</button>
          <span>组内 {current} / {last}</span>
          <button type="button" aria-label="组内下一页" disabled={pending || current===last} onClick={()=>goToMemberPage(current+1)}>›</button>
        </div></div>}
      </div>}
    </div>;
  }

  return <section className="mb-list" aria-label="邮箱邮件列表">
    <div className="mb-tools" ref={top}>
      <select disabled={review} aria-label="邮件文件夹" value={folder} onChange={e=>{setFolder(e.target.value);reset()}}>
        <option value="">全部文件夹{data ? " · "+data.total : ""}</option>
        {folders.map(f=><option key={f.ref} value={f.ref}>{f.name} · {f.status==="loading"?"读取中":f.status==="failed"?"读取失败":f.count}</option>)}
      </select>
      <label>
        <MagnifyingGlassIcon size={20} aria-hidden="true"/>
        <input disabled={review} type="search" aria-label="搜索主题、联系人、正文或附件" placeholder="主题、联系人、正文或附件" value={review?"":text} maxLength={160} onChange={e=>setText(e.target.value)}/>
      </label>
      <button type="button" disabled={!!loading && !error} onClick={()=>setRefresh(n=>n+1)} aria-label="刷新" title="刷新"><ArrowClockwiseIcon size={20} aria-hidden="true"/></button>
    </div>
    <div className="mb-view">
      <div className="mb-modes" role="group" aria-label="邮件分组">
        {(Object.keys(modes) as Array<keyof typeof modes>).map(key=>
          <button key={key} type="button" aria-pressed={mode===key} onClick={()=>{setMode(key);reset()}}>{modes[key]}</button>)}
      </div>
      {!error && pager}
    </div>
    {mode==="thread" && <p className="mb-hint">按邮件标识及回复引用关联。缺少关联信息的邮件单独显示。</p>}
    {mode==="subject" && <p className="mb-hint">忽略回复和转发前缀后合并同名主题。查看实际往来请选择“按会话”。</p>}
    {selected.length>0 && <div className="mb-selection">
      <span role="status">共选 {selected.length} 封，可在左侧交流</span>
      <button type="button" aria-pressed={review} onClick={()=>{
        setReview(!review); reset();
      }}>{review?"返回列表":"仅看已选"}</button>
      <button type="button" onClick={()=>onSelection([])}>清空选择</button>
      <Management key={selected.join(",")} ids={selected} folders={folders} disabled={!!loading||error||!!data?.failed}
        request={request} onUnauthorized={onUnauthorized} onFlags={marks=>{setFlags(marks);setFeedback("")}}
        onResult={(message,moved)=>{
          setFeedback(message);
          if (moved) {onSelection([]);setFlags({});reset()}
          setRevision(n=>n+1);
        }}/>
    </div>}
    {feedback && <p role="status" className="mb-hint">{feedback}</p>}
    {overflow && <p role="alert" className="mb-warning">最多可选 {limit} 封，本次未添加。请先取消部分选择。</p>}
    {review && data && !loading && !error && data.matched<selected.length &&
      <p role="alert" className="mb-warning">有 {selected.length-data.matched} 封已选邮件当前不可见，请刷新或清空后重选。</p>}
    <div className="mb-info">
      <span role="status">{error ? "读取失败，请刷新重试" : data?.failed ? "无法更新文件夹，请检查邮箱连接后刷新" :
        loading ? "正在读取邮件"+(folders.length?" · "+folders.filter(f=>f.status!=="loading").length+" / "+folders.length+" 个文件夹":"…") :
        query || review ? "匹配 "+data?.matched+" 封" : "可见 "+visible+" 封"}
        {!loading && !error && mode!=="time" && data && " · "+data.group_count+" 组"}
      </span>
      {!error && data && (index || showScope) && <details className="mb-index">
        <summary>
          {index && <span>正文索引 {index.indexed} / {data.total}</span>}
          {!!index?.partial && <span className="mb-issue"><WarningIcon aria-hidden="true"/>{index.partial} 个文件提取不全</span>}
          {!!index?.outdated && !index.running && <span>{index.outdated} 封可重新解析</span>}
          {showScope && <span>{gap ? "IMAP 差 "+gap+" 封" : partial.length ? "邮件范围不完整" : "可见数量低于历史记录"}</span>}
          <CaretDownIcon size={16} aria-hidden="true"/>
        </summary>
        <div className="mb-details">
          {index && <>
            <strong>全邮箱正文索引 {index.indexed} / {data.total} 封 · 附件 {index.files - (index.inline || 0)} 个{!!index.inline && <> · 内嵌图 {index.inline} 张</>}</strong>
            {!!index.partial && <span>{index.partial} 个{index.inline ? "文件（含内嵌图）" : "附件"}未能完整提取，仍可搜索文件名。</span>}
            {index.remote && <span>建立索引时，支持的附件将发送至已配置的解析服务。</span>}
            {!index.running && (index.indexed<data.total || index.outdated>0) &&
              <button type="button" disabled={!!loading || changing} onClick={()=>void updateIndex("start")}
                title={`只读下载全邮箱尚未索引的邮件原件，加密保存在${isHosted() ? "服务端" : "本机"}`}>建立正文和附件索引</button>}
          </>}
          {showScope && <>
            <strong>当前范围可见 {visible} 封 · 服务器报告 {reported} 封</strong>
            {partial.length>0 && <span>本次可见 / 服务器报告　{partial.map(f=>f.name+" "+f.count+" / "+f.reported+" 封").join("，")}。</span>}
            {history.map(f=><span key={f.ref}>{f.name}曾报告 {f.historical} 封，本次可见 {f.count} 封。历史记录仅供参考。</span>)}
            <span>{gap || history.length?"如需查看更早的邮件，请在网页版邮箱检查 IMAP 客户端收取范围，调整后刷新。":"部分邮件头缺失或数量发生变化，请刷新重试。"}</span>
          </>}
        </div>
      </details>}
    </div>
    {index && !error && <>
      {index.running ? <div className="mb-progress">
        <span role="status">{index.local?`整理${isHosted() ? "服务端" : "本机"}缓存`:"建立索引"} {index.done} / {index.total} 封</span>
        <button type="button" disabled={changing} onClick={()=>void updateIndex("cancel")}>取消索引</button>
      </div> : index.cancelled && <p role="status" className="mb-warning">已取消，已建索引保留</p>}
      {!!index.errors && <p role="alert" className="mb-warning">{index.errors} 封索引失败，请检查连接后重试。</p>}
      {indexError && <p role="alert" className="mb-warning">无法更新索引任务，请刷新后重试。</p>}
    </>}
    {failed.length>0 && <p role="alert" className="mb-warning">{failed.map(f=>f.name).join("、")} 读取失败，请刷新重试。</p>}
    {!error && data && <div className="mb-rows">
      {data.items.map(mail)}
      {data.groups?.map(groupRow)}
      {!loading && !data.matched && !data.failed && !failed.length && <p className="mb-empty">{query?"没有匹配的邮件，正文和附件仅搜索已建索引的内容。":"当前范围没有可见邮件。"}</p>}
    </div>}
    {!error && pager && <div className="mb-foot">{pager}</div>}
  </section>;
}
