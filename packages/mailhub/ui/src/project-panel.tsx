import { isHosted } from "./hosted-account.js";
import { ArrowsOutSimpleIcon } from "@phosphor-icons/react/dist/csr/ArrowsOutSimple";
import { AssistantAnswer } from "./assistant-answer.js";
import { useCallback, useEffect, useRef, useState } from "react";
import { ProjectSettings, projectKinds, type ProjectSpec } from "./project-settings.js";
import { DiscoveryReport, type Discovery, type Tracking, type TrackerTab } from "./discovery-report.js";
import "./project-panel.css";

export type Period = "day" | "week" | "all";
export type ProjectRequest = <T>(path: string, options?: {method?: string; body?: unknown}) => Promise<T>;
interface Activity {
  id: string; source: string; topic: string; kind: string; summary: string; status: string;
  quote: string; subject: string; sender: string; date: string; owner: string; due: string | null;
  expected_revision: string | null; stale: boolean; source_part: number;
}
interface Item {
  revision: string;
  topic: string; summary: string; owner: string; due: string | null; risk: string | null;
  due_check: boolean; closed: boolean; source: string; plan_source: string | null; risk_source: string | null;
}
interface ReplyDraft {
  draft_id: string; change_id: string; task_id: string; revision: number; subject: string; body: string;
}
interface Dashboard {
  discovery?: Discovery;
  tracking?: Tracking;
  account: {email_address: string; imap_host: string; auto_sync: boolean; connected: boolean; scope?: string} | null;
  reply_drafts?: ReplyDraft[];
  projects: ProjectSpec[];
  selected: string | null;
  coverage: {running?: boolean; error?: string; last_sync?: string; total?: number; visible?: number;
    has_more?: boolean; counts?: Record<string, number>};
  report: {period: Period; date: string; text: string; items: Item[]; changes: Activity[]; pending: Activity[]; history: Activity[]} | null;
  scheduled_report?: {period: "day" | "week"; date: string; text: string; generated_at: string} | null;
  partial?: {id: string; subject: string}[];
  unassigned: {id: string; subject: string; sender: string}[];
}
interface Props {
  focusReport?: boolean;
  onTab?:(tab:TrackerTab)=>void;
  requestedTab?: TrackerTab;
  api: ProjectRequest;
  code: string;
  period: Period;
  onCode: (code: string) => void;
  onPeriod: (period: Period) => void;
  onSource: (code: string, id: string) => void;
  onGateway: () => void;
  onUnauthorized: () => void;
  model: string;
  refreshKey: number;
}
const primary = "resume-screening__button resume-screening__button--primary";
const secondary = "resume-screening__button resume-screening__button--secondary";
const link = "resume-screening__link-button";
const kinds: Record<string, string> = projectKinds;
const periods = { day: "日报", week: "周报", all: "全部记录" };
const issues: Record<string, string> = {
  project_account_changed: "当前邮箱已切换，请刷新后再操作。",
  model_gateway_unconfigured: "请先在设置中连接模型。",
  project_task_not_found: "待办记录已变化，请刷新。",
  project_alias_conflict: "这个别名已经被占用。请使用与专用邮箱不同、只属于该项目的地址。",
  project_sensitive_responsibility: "Agent 职责中可能有敏感信息，请移除联系方式、证件号或凭据后重试。",
  project_connection_failed: "未能连接专用邮箱。请检查 IMAP 服务、服务器地址和授权码。",
  project_revision_conflict: "这条事项已有更新，请核对最新状态后再操作。",
  project_sync_active: "正在收取邮件，请等检查完成后再操作。",
  project_source_unavailable: "原件已不可用。请核对邮箱连接和原邮件后再操作。",
  project_name_taken: "这个项目名称已存在，请直接选择该项目。",
  project_name_invalid: "请填写项目名称，避免包含联系方式或敏感信息。",
  project_assignment_invalid: "请先选择归属项目或填写新项目名称。",
  project_stopped: "同步已停止。再次同步会从上次记录继续。",
  imap_uidvalidity_changed: "服务器重新分配了邮件编号。请重新核对收件箱，已经确认的项目记录会保留。",
  project_sync_failed: "收件未完成，请检查邮箱授权和网络后重新同步。",
};

function ProjectReply({draft, current, busy, save}: {
  draft: ReplyDraft; current: boolean; busy: boolean;
  save: (value: Pick<ReplyDraft, "subject" | "body" | "revision">) => Promise<boolean>;
}) {
  const [edits, setEdits] = useState<ReplyDraft | null>(null);
  const value = edits ?? draft;
  const conflict = value.revision !== draft.revision;
  return <details className="project-panel__reply">
    <summary>{draft.subject} · {current ? "待核对" : "事项已更新"}</summary>
    <p className="project-panel__meta">任务 {draft.task_id}</p>
    {!current && <p className="project-panel__warning">原事项已有更新，请核对最新项目记录。这份草稿仅供查阅。</p>}
    {conflict && <p role="alert">草稿已有新版本，请保留需要的文字后重新载入。</p>}
    <label>主题<input maxLength={200} value={value.subject} readOnly={!current || busy}
      onChange={e => setEdits({...value, subject:e.target.value})}/></label>
    <label>正文<textarea maxLength={8000} rows={5} value={value.body} readOnly={!current || busy}
      onChange={e => setEdits({...value, body:e.target.value})}/></label>
    <div className="project-panel__actions">
      {current && <button type="button" className={secondary}
        disabled={!edits || conflict || busy || !value.subject.trim() || !value.body.trim()}
        onClick={async () => {
          const {subject, body, revision} = value;
          if (await save({subject, body, revision})) setEdits(null);
        }}>保存草稿</button>}
      {edits && <button type="button" className={link} disabled={busy} onClick={() => setEdits(null)}>
        {conflict ? "载入新版本" : "撤销修改"}
      </button>}
    </div>
  </details>;
}

export function ProjectPanel({api, code, period, onCode, onPeriod, onSource, onGateway, onUnauthorized, model, refreshKey, focusReport, requestedTab,onTab}: Props) {
  const [choice, setChoice] = useState<TrackerTab | undefined>(requestedTab);
  useEffect(() => { if (refreshKey && requestedTab) setChoice(requestedTab); }, [refreshKey, requestedTab]);
  const pendingHeading = useRef<HTMLHeadingElement>(null);
  const [data, setData] = useState<Dashboard | null>(null);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const version = useRef(0);
  const handleError = useCallback((err: unknown) => {
    if (err instanceof Error && err.message === "unauthorized") onUnauthorized();
    else setError(issues[err instanceof Error ? err.message : ""] || `操作未完成，请检查${isHosted() ? "工作台" : "本机服务"}并重试。`);
  }, [onUnauthorized]);

  const refresh = useCallback(async (selected = code) => {
    const id = ++version.current;
    try {
      const args = new URLSearchParams({code: selected, period});
      const result = await api<Dashboard>("?" + args.toString());
      if (id !== version.current) return;
      setData(result);
      setError("");
      if (selected !== (result.selected ?? "")) onCode(result.selected ?? "");
    } catch (err) {
      if (id === version.current) handleError(err);
    }
  }, [api, code, period, onCode, handleError]);
  const running = data?.coverage.running === true || data?.tracking?.running === true;
  useEffect(() => {
    if (refreshKey) {
      setNotice("");

    }
  }, [refreshKey]);
  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), running ? 1800 : 60000);
    return () => { version.current += 1; window.clearInterval(timer); };
  }, [refresh, running, refreshKey]);

  async function change(path: string, body: unknown) {
    if (busy) return false;
    setBusy(true);
    setError("");
    setNotice("");
    version.current += 1;
    try {
      await api(path, {method: "POST", body});
      const next = path === "/configure" ? (body as ProjectSpec).code : path === "/disconnect" ? "" : code;
      if (next !== code) onCode(next);
      if (path === "/configure") setEditing(false);
      await refresh(next);
      if (path.endsWith("/review")) setNotice((body as {approve: boolean}).approve ? "已确认，跟踪清单和报告已更新。" : "已驳回，报告不会引用这项建议。");
      if (path.includes("/reply-drafts/")) setNotice("已保存项目回复草稿，未发送。");
      return true;
    } catch (err) {
      if (path === "/discovery/assignment") await refresh();
      if (path.endsWith("/review") || path.includes("/reply-drafts/")) await refresh();
      handleError(err);
      return false;
    } finally {
      setBusy(false);
    }
  }

  if (!data) return <div role="status">{error || "正在读取项目…"} {error && <button className={link} onClick={() => {setError(""); void refresh();}}>重试</button>}</div>;
  const personal = !!data.tracking || !!data.discovery;
  const tab: TrackerTab = !personal ? "dedicated" : choice ?? (focusReport || !data.account ? "summary" : "dedicated");
  const switchTab = (next:TrackerTab) => {
    setChoice(next);onTab?.(next);
    setEditing(false);
    setError("");
    setNotice("");
    if (focusReport) {
      const url = new URL(window.location.href);
      url.searchParams.set("tab",next);
      window.history.replaceState(window.history.state,"",url.pathname+url.search);
    }
  };
  const count=data.discovery?.groups.reduce((n,g)=>n+(g.tasks?.filter(t=>!t.done).length??0),0);
  const tabs = personal && <nav className="tracker-tabs" aria-label="项目视图">
    {([["summary","项目汇总"],["tasks","待办"],["calendar","日历"],["dedicated","专用邮箱"]] as const)
      .filter(([key])=>!focusReport || key!=="dedicated")
      .map(([key,label])=><button type="button" key={key} aria-pressed={key===tab} onClick={()=>switchTab(key)}>{label}{key==="tasks"&&!!count&&<span aria-hidden="true"> {count}</span>}</button>)}
    {!focusReport && tab!=="dedicated" && <a href={"?report=projects&tab="+tab} aria-label="展开视图" title="展开视图"><ArrowsOutSimpleIcon size={20}/></a>}
  </nav>;
  if (focusReport || tab!=="dedicated") return <section className="project-panel" aria-label="项目跟踪">
    {error && <p role="alert" className="project-panel__warning">{error}</p>}
    {personal
      ? <DiscoveryReport tabs={tabs} key={data.tracking?.scope} report={data.discovery} tracking={data.tracking} tab={tab}
          previewCalendar={data.tracking ? text => api("/discovery/calendar-import", {
            method: "POST", body: {text, scope:data.tracking?.scope},
          }) : undefined}
          save={(path,body)=>change("/discovery/"+path,{...body,scope:data.tracking?.scope})}
          busy={busy} onGateway={onGateway} model={model} open={id => onSource("discovery", id)}/>
      : <p role="status">请先在工作台设置中连接邮箱，再查看项目汇总和日历。</p>}
  </section>;
  const { account, projects, report, coverage, unassigned } = data;
  const counts = coverage.counts ?? {};
  const selected = data.selected ?? "";
  const agent = projects.find(project => project.code === selected)?.agent;
  const scheduled = data.scheduled_report;
  const source = (id: string, label = "查看原件") => <button type="button" className={link} onClick={() => onSource(selected,id)}>{label}</button>;
  const lastSync = coverage.last_sync ? new Date(coverage.last_sync).toLocaleString("zh-CN", { hour12:false }) : "";
  const problem = coverage.error;
  const progress = Object.values(counts).reduce((a,b) => a+b, 0);
  const failures = (counts.retry ?? 0) + (counts.partial ?? 0);
  const maySync = !!model && !busy;
  const reminders = report?.items.filter(i => !i.closed && (i.risk || i.due_check)) ?? [];

  return <section className="project-panel" aria-label="项目跟踪">
    {tabs}
    {error && <p role="alert" className="project-panel__warning">{error}</p>}
    {notice && <p role="status" className="project-panel__notice">{notice}</p>}
    {editing ? <ProjectSettings account={account} projects={projects} selectedCode={selected} onChange={change} onClose={() => {setEditing(false); setError("");}}/> :
      !account || !projects.length ?
      <div className="project-panel__intro">
        <svg viewBox="0 0 68 62" width="62" height="58" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
          <rect x="5" y="9" width="50" height="36" rx="6"/><path d="m6 14 24 17 24-17"/>
          <circle cx="49" cy="41" r="14" fill="white"/><path d="m42 41 5 5 9-10"/>
        </svg>
        <h2>{account ? "添加第一个项目" : "从抄送邮件跟踪项目"}</h2>
        <p>{account ? account.email_address + " 已连接。添加项目编号后，就可以开始同步。" : "将项目往来抄送至专用邮箱。Agent 从邮件和附件中找出交期、责任人和风险，等你确认后再写入跟踪清单。"}</p>
        <button type="button" className={primary} onClick={() => setEditing(true)}>{account ? "添加项目" : "连接专用邮箱"}</button>
        <ol>
          <li><strong>按项目归档</strong><span>用项目编号或收件别名识别往来，无法归属的邮件留待认领。</span></li>
          <li><strong>核对变化</strong><span>对照原件确认新计划。供应商的延期建议会单独提示。</span></li>
          <li><strong>生成报告</strong><span>按日或按周汇总已确认变化，持续提醒到期未结的事项。</span></li>
        </ol>
      </div> :
      <>
        <div className="project-panel__row">
          <select aria-label="选择项目" value={selected} onChange={e => {onCode(e.target.value); setNotice(""); setError("");}}>
            {projects.map(p => <option key={p.code} value={p.code}>{p.name} · {p.code}</option>)}
          </select>
          <div className="project-panel__actions">
            <button type="button" className={link} onClick={() => setEditing(true)}>项目设置</button>
            <button type="button" className={secondary} disabled={running ? busy : !maySync}
              onClick={() => void change(running ? "/stop" : "/sync", {})}>{running ? "停止同步" : "同步邮件"}</button>
          </div>
        </div>
        <p className="project-panel__meta">{account.email_address} · {running ? "正在收取和分析…" : lastSync ? "上次同步 " + lastSync : "尚未同步"} · {account.auto_sync ? "每 5 分钟同步" : "手动同步"}</p>
        {!model && <p className="project-panel__warning">配置 AI 服务后才能分析邮件。 <button className={link} onClick={onGateway}>打开设置</button></p>}
        {problem && <p role="alert" className="project-panel__warning">{issues[problem] ?? "本次收件未完成。请检查连接后重试。"}
          {problem === "imap_uidvalidity_changed" && <button className={link} disabled={busy || running} onClick={() => void change("/sync",{reset:true})}>重新核对收件箱</button>}
        </p>}
        {coverage.total !== undefined && <details className="project-panel__coverage">
          <summary>服务器 {coverage.total} 封 · 可见 {coverage.visible} 封 · 已登记 {progress} 封{failures ? " · " + failures + " 封需检查" : ""}</summary>
          <p>已分析 {counts.processed ?? 0} · 解析不完整 {counts.partial ?? 0} · 待重试 {counts.retry ?? 0} · 已去重 {counts.duplicate ?? 0} · 已排除 {counts.excluded ?? 0} · 跨项目隔离 {counts.ambiguous ?? 0} · 待认领 {counts.unassigned ?? 0}</p>
          {coverage.visible !== coverage.total && <p>服务器限制了可见邮件，请检查邮箱客户端的历史收取范围。</p>}
          {data.partial?.map(m=><div key={m.id} className="project-panel__row"><span>解析不完整 · {m.subject}</span>{source(m.id)}</div>)}
          {failures > 0 && <p>下次同步会重试失败的邮件。上方仅列出当前项目解析不完整的原件。</p>}
        </details>}
        {report && <>
          <div className="project-panel__summary">
            <div>{report.pending.length ? <button className="project-panel__jump" onClick={()=>pendingHeading.current?.scrollIntoView({block:"start"})}>待确认 ↓</button> : <span>待确认</span>}<b>{report.pending.length}</b></div>
            <div><span>风险与到期</span><b>{reminders.length}</b></div>
            <div><span>未结事项</span><b>{report.items.filter(i=>!i.closed).length}</b></div>
          </div>
          <div className="project-panel__row">
            <h3>项目报告</h3>
            <div className="project-panel__period" role="group" aria-label="报告周期">
              {(Object.keys(periods) as Period[]).map(key => <button key={key} aria-pressed={report.period === key} onClick={()=>onPeriod(key)}>{periods[key]}</button>)}
            </div>
          </div>
          {agent && <p className="project-panel__meta">
            {agent.responsibility && <>{agent.responsibility} · </>}
            跟踪{agent.kinds.map(kind => kinds[kind]).join("、")} · {agent.include_attachments ? "含附件" : "仅主题与正文"} · {" "}
            {agent.cadence === "manual" ? "手动查看" : (agent.cadence === "day" ? "每日 " : "每周五 ") + agent.report_time + `（北京时间）生成${isHosted() ? "" : "本地"}` + periods[agent.cadence]}
          </p>}
          {scheduled && <details>
            <summary>上次自动生成的{periods[scheduled.period]} · {scheduled.date} {scheduled.generated_at.slice(11,16)}（北京时间）</summary>
            <article className="project-panel__report">
              <AssistantAnswer text={scheduled.text}/>
              <a className={link} href={"data:text/plain;charset=utf-8," + encodeURIComponent(scheduled.text)} download={selected + "-" + scheduled.date + "-定时" + periods[scheduled.period] + ".txt"}>下载定时报告</a>
            </article>
          </details>}
          <article className="project-panel__report">
            <AssistantAnswer text={report.text}/>
            <div className="project-panel__actions">
              <a className={link} href={"data:text/plain;charset=utf-8," + encodeURIComponent(report.text)} download={selected + "-" + report.date + "-" + periods[report.period] + ".txt"}>下载报告</a>
              <span>{isHosted() ? "跟踪清单" : "本地跟踪清单"}</span>
            </div>
          </article>
          {report.changes.length>0 && <details>
            <summary>本期依据 · {report.changes.length}</summary>
            {report.changes.map(e=><div className="project-panel__row" key={e.id}><span>{e.summary}</span>{source(e.source)}</div>)}
          </details>}
          {!!data.reply_drafts?.length && account.scope && <>
            <h3>验收回复草稿</h3>
            <p className="project-panel__meta">专用邮箱只接收邮件。请核对原件和验收范围，保存草稿不会发送邮件。</p>
            {data.reply_drafts.map(draft => {
              const entry = report.history.find(e => e.id === draft.change_id);
              return <article key={draft.draft_id} className="project-panel__entry">
                <ProjectReply draft={draft} busy={busy} current={report.items.some(i => i.revision === draft.change_id)}
                  save={value => change("/"+selected+"/reply-drafts/"+draft.change_id, {...value,scope:account.scope})}/>
                {entry && source(entry.source, "核对原件")}
              </article>;
            })}
          </>}
          <h3 ref={pendingHeading}>待你确认</h3>
          {!report.pending.length && <p className="project-panel__meta">{running ? "正在分析新邮件…" : lastSync ? "目前没有待确认的变化。" : "同步邮件后，新的项目建议会显示在这里。"}</p>}
          {report.pending.map(e=>{
            const current = report.items.find(i => i.revision === e.expected_revision);
            return <article className="project-panel__entry" key={e.id}>
              <div className="project-panel__row"><strong>{e.topic}</strong><span className="project-panel__kind">{kinds[e.kind]}</span></div>
              <p>{e.summary}</p>
              <p className="project-panel__meta">{e.owner || "负责人待定"}{e.due && " · " + (e.kind === "risk" ? "建议日期 " : "日期 ") + e.due}
              {current?.due && " · 原计划 " + current.due}</p>
              <blockquote>{e.quote}</blockquote>
              <p className="project-panel__meta">{e.sender} · {e.subject} · {e.source_part === 0 ? "主题" : e.source_part === 1 ? "正文" : "附件"} </p>
              {e.stale && <p className="project-panel__warning">已有较新的确认记录，旧建议不能覆盖现有计划。</p>}
              <div className="project-panel__actions">
                {source(e.source)}
                <button type="button" className={secondary} disabled={busy} onClick={()=>void change("/"+selected+"/review",{id:e.id,approve:false,expected_revision:e.expected_revision})}>驳回</button>
                <button type="button" className={primary} disabled={busy || e.stale} onClick={()=>void change("/"+selected+"/review",{id:e.id,approve:true,expected_revision:e.expected_revision})}>{e.kind==="risk" ? "记录风险" : "确认变化"}</button>
              </div>
            </article>;
          })}
          {report.items.length>0 && <><h3>跟踪清单</h3>
            {report.items.map(i => <article key={i.topic} className="project-panel__entry">
              <strong>{i.topic} · {i.owner || "负责人待定"}</strong>
              <p>{i.closed ? "已结束" : i.due ? "计划日期 " + i.due : "日期待定"}{i.due_check && " · 已到期，请核实结果"}</p>
              <p>{i.summary}</p>{i.risk && i.risk !== i.summary && <p>{i.risk}</p>}
              <div className="project-panel__actions">{source(i.source)}{i.plan_source && i.plan_source !== i.source && source(i.plan_source,"计划依据")}{i.risk_source && i.risk_source !== i.source && source(i.risk_source,"风险依据")}</div>
            </article>)}</>}
          {report.history.length>0 && <details><summary>确认与驳回记录 · {report.history.length}</summary>
            {[...report.history].reverse().map(e=><div className="project-panel__row" key={e.id}><span>{e.status==="approved" ? "已确认" : "已驳回"} · {e.summary}</span>{source(e.source)}</div>)}</details>}
        </>}
        {unassigned.length>0 && <details>
          <summary>待认领邮件 · {unassigned.length}</summary>
          <p>请核对发件人和主题。认领后将交给当前项目的模型分析，项目审阅者可查看原件。</p>
          {unassigned.map(m=><div className="project-panel__row" key={m.id}>
            <span>{m.subject || "无主题"} · {m.sender}</span>
            <button className={secondary} disabled={running || !maySync} onClick={()=>void change("/"+selected+"/claim",{source:Number(m.id)})}>归入 {selected}</button>
          </div>)}
        </details>}
      </>}
  </section>;
}
