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
  id: string;
  folder: string;
  subject: string;
  name: string;
  address: string;
  date: string;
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

const modes = { time:"按时间", subject:"按主题", sender:"按发件人" };
const limit = 500;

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
  const selectedOnly = review && selected.length ? selected : undefined;
  const folder = review ? "" : folderFilter;
  const query = review ? "" : search;
  const chosen = new Set(selected);
  const [refresh, setRefresh] = useState(0);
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
        if (result.loading) timer = window.setTimeout(load, 1200);
        else if (!result.failed) {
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
  }, [request, onUnauthorized, folder, query, page, refresh, mode, expanded, memberPage, selectedOnly]);

  const folders = data?.folders ?? [];
  const scope = folders.filter(f => !folder || f.ref === folder);
  const failed = scope.filter(f => f.status === "failed");
  const partial = scope.filter(f => f.status === "partial");
  const history = scope.filter(f => (f.historical ?? 0) > f.reported && f.status !== "failed");
  const reported = scope.reduce((n,f) => n+f.reported, 0);
  const visible = scope.reduce((n,f) => n+f.count, 0);
  const loading = data?.loading || pending;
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
      <button type="button" className="mb-row" aria-label={[sender,item.subject||"（无主题）",label,localDate(item.date)].join(" ")} onClick={()=>open(item.id)}>
        <span className="mb-sender" title={item.address || sender}>{sender}</span>
        <span className="mb-subject" title={item.subject}>{item.subject || "（无主题）"}</span>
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
          <span aria-hidden="true">{show?"▾":"▸"}</span>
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
        <svg width="17" height="17" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>
        <input disabled={review} type="search" aria-label="搜索主题或发件人" placeholder="搜索主题或发件人" value={review?"":text} maxLength={160} onChange={e=>setText(e.target.value)}/>
      </label>
      <button type="button" disabled={!!loading && !error} onClick={()=>{reset();setRefresh(n=>n+1)}}>刷新</button>
    </div>
    <div className="mb-modes" role="group" aria-label="邮件分组">
      {(Object.keys(modes) as Array<keyof typeof modes>).map(key=>
        <button key={key} type="button" aria-pressed={mode===key} onClick={()=>{setMode(key);reset()}}>{modes[key]}</button>)}
    </div>
    {selected.length>0 && <div className="mb-selection">
      <span role="status">共选 {selected.length} 封，可在左侧交流</span>
      <button type="button" aria-pressed={review} onClick={()=>{
        setReview(!review); reset();
      }}>{review?"返回列表":"仅看已选"}</button>
      <button type="button" onClick={()=>onSelection([])}>清空选择</button>
    </div>}
    {overflow && <p role="alert" className="mb-warning">最多可选 {limit} 封，本次未添加。请先取消部分选择。</p>}
    {review && data && !loading && !error && data.matched<selected.length &&
      <p role="alert" className="mb-warning">有 {selected.length-data.matched} 封已选邮件当前不可见，请刷新或清空后重选。</p>}
    <div className="mb-info">
      <span role="status">{error ? "读取失败，请刷新重试" : data?.failed ? "无法更新文件夹，请检查邮箱连接后刷新" :
        loading ? "正在读取邮件"+(folders.length?" · "+folders.filter(f=>f.status!=="loading").length+" / "+folders.length+" 个文件夹":"…") :
        query || review ? "匹配 "+data?.matched+" 封" : "可见 "+visible+" 封"}
        {!loading && !error && mode!=="time" && data && " · "+data.group_count+" 组"}
        {data && !error && !loading && !data.failed && !failed.length && reported>visible && " · 服务器报告 "+reported+" 封"}
      </span>
      {pager}
    </div>
    {!loading && !data?.failed && !error && (partial.length>0 || history.length>0) && <details className="mb-warning">
      <summary>{partial.length ? "邮件范围不完整" : "当前可见数量低于历史记录"} · 查看详情</summary>
      {partial.length>0 && <p>本次可见 / 服务器报告　{partial.map(f=>f.name+" "+f.count+" / "+f.reported+" 封").join("，")}。</p>}
      {history.map(f=><p key={f.ref}>{f.name}曾报告 {f.historical} 封，本次可见 {f.count} 封。历史记录仅供参考。</p>)}
      <p>{reported>visible || history.length?"如需查看更早的邮件，请在网页版邮箱检查 IMAP 客户端收取范围，调整后刷新。":"部分邮件头缺失或数量发生变化，请刷新重试。"}</p>
    </details>}
    {failed.length>0 && <p role="alert" className="mb-warning">{failed.map(f=>f.name).join("、")} 读取失败，请刷新重试。</p>}
    {!error && data && <div className="mb-rows">
      {data.items.map(mail)}
      {data.groups?.map(groupRow)}
      {!loading && !data.matched && !data.failed && !failed.length && <p className="mb-empty">{query?"没有匹配的邮件，试试其他主题或发件人。":"当前范围没有可见邮件。"}</p>}
    </div>}
    {!error && pager && <div className="mb-foot">{pager}</div>}
  </section>;
}
