import { isHosted } from "./hosted-account.js";
import {Desk} from "./workday.js";
import {calendarDownload, validCalendarDay} from "./project-calendar.js";
import { useContext,useEffect, useState, useRef } from "react";
import "./assistant-panel.css";

const kinds = {
  identity: "身份与称谓",
  focus: "重点关注",
  role: "项目职责",
  relationship: "业务关系",
  style: "写作习惯",
  preference: "个人偏好",
};
type Kind = keyof typeof kinds;
const ownershipLabels = { unknown: "分工未明确", owner: "本人负责", observer: "已交接或仅关注" };
interface Memory {
  id: string;
  availability: string;
  expires?: string | null;
  disabled?: boolean;
  kind: Kind;
  ownership?: keyof typeof ownershipLabels;
  risks_only?: boolean;
  text: string;
  confirmed: boolean;
  confidence?: "high" | "medium" | "low";
  question?: string;
  history?: { at: string; text: string; origin: string }[];
  project: string;
  origin: string;
  reason: string;
  replaces: string;
  evidence: string[];
  updated: string;
}
type MemoryDraft = Pick<Memory, "id" | "kind" | "project" | "text" | "expires" | "ownership" | "risks_only">;

function roleSettings(m: Memory) {
  if (m.kind !== "role" || !m.project) return "";
  return " · " + ownershipLabels[m.ownership ?? "unknown"] + (m.risks_only ? " · 只提醒重大风险" : "");
}
interface Reminder {
  task:string;group:string;snooze?:string;
  high?: boolean;
  overdue?: boolean;
  id: string;
  project: string;
  kind?: "deadline" | "review";
  due: string | null;
  text: string;
  role: string;
  estimated: boolean;
  source: string;
  dismissed: boolean;
}
interface Personal {
  auto_style?:boolean;
  research_available?:boolean;
  subscriptions?:string[];
  research_status?:Record<string,{day:string;result:string}>;
  channels?:string[];
  channel?:string;
  delivery?: "daily" | "urgent" | "overdue" | "both";
  notification?: { day: string; clock?: string; result: string; channel: string; count?: number; incremental?: boolean };
  tracking_scope?:string;
  engine: string;
  version: number;
  scope: string;
  account: string;
  paused: boolean;
  temporary: boolean;
  muted: boolean;
  auto: boolean;
  items: Memory[];
  projects: { id: string; name: string; status: string; sources: { id: string; subject: string }[] }[];
  relations?: Record<string, Record<string, number>>;
  analysis_at?: string;
  sample_count?: number;
  reminders: Reminder[];
  references: {
    id?: string;
    manual?: boolean;
    source_date?: string;
    date_label?: string;
    reliability?: string;
    reliability_reason?: string;
    project: string;
    title: string;
    source: string;
    url?: string;
    summary: string;
    quote: string;
    at: string;
  }[];
}
export type AssistantRequest = (body?: Record<string, unknown>) => Promise<Personal>;
const errors: Record<string, string> = {
  personal_changed: "资料已变化，请核对最新内容后重试。",
  personal_paused: "请先启用记忆并恢复学习。",
  style_no_sample: "项目中还没有可供学习的本人发件。",
  personal_no_sources: "请先在项目跟踪中分析邮箱。",
  reference_empty: `请提供资料或在${isHosted() ? "服务端" : "本机"}配置知识库或公开来源。`,
  reference_no_match: "资料中没有找到可核对的相关内容，已保留已有参考。",
  reference_unavailable: `无法读取配置的资料来源，请检查${isHosted() ? "服务端" : "本机"}目录或网络。`,
  reference_source_invalid: "资料包含敏感内容或来源配置不正确。",
  chat_busy: "正在分析，请稍后重试。",
  model_gateway_unconfigured: "请先在设置中连接模型。",
};
export function usePersonal(api: AssistantRequest | undefined, account: string, refresh: unknown) {
  const [data, setData] = useState<Personal>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [retry, again] = useState(0);
  const uid = useRef(0);
  useEffect(() => {
    ++uid.current;
    setData(undefined);
    setBusy("");
    setError("");
  }, [account, api]);
  useEffect(() => {
    if (!api || !account) return;
    let live = true;
    async function load() {
      const key = uid.current;
      try {
        const next = await api!();
        if (live && key === uid.current) {
          setData((old) => (old?.scope === next.scope && old.version > next.version ? old : next));
          setError((prev) => (prev.startsWith("助理暂时") ? "" : prev));
        }
      } catch {
        if (live && key === uid.current) setError("助理暂时无法更新，请重试。");
      }
    }
    void load();
    const timer = window.setInterval(load, 60000);
    return () => {
      live = false;
      window.clearInterval(timer);
    };
  }, [api, account, refresh, retry]);
  async function change(action: string, values: Record<string, unknown> = {}) {
    if (!data || !api || busy) return false;
    setBusy(action);
    setError("");
    const key = ++uid.current;
    try {
      const next = await api({ ...values, action, scope: data.scope, version: data.version });
      if (key !== uid.current) return false;
      setData(next);
      return true;
    } catch (e) {
      if (key === uid.current) {
        const code = e instanceof Error ? e.message : "";
        if (code === "personal_changed") {
          try {
            const fresh = await api();
            if (key === uid.current) setData(fresh);
          } catch {
            /* Show conflict below. */
          }
        }
        setError(errors[code] ?? "操作未完成，请检查邮箱和模型连接后重试。");
      }
      return false;
    } finally {
      if (key === uid.current) setBusy("");
    }
  }
  return { data: account ? data : undefined, error, busy, change, reload: () => again((n) => n + 1) };
}

function calendar(r: Reminder, due: string) {
  const start = new Date(Math.max(new Date(due+"T09:00:00+08:00").getTime(),Date.now()+30*60000));
  const title = (r.estimated ? "[预估] " : "") + r.project + " · " + r.text;
  return calendarDownload([{ id: r.id, title, start, alarm: true }]);
}
const tabs = ["个人画像", "记忆", "提醒", "项目参考"] as const;
const robotName = (channel: string) => channel === "wecom" ? "企业微信" : "钉钉";
const reminderStatus = (r: Reminder) => !r.dismissed ? "待处理" : r.snooze ? "稍后提醒" : "已处理提醒";
const usable = (m: Memory) => ["已确认", "自动生效", "暂定参考"].includes(m.availability);
const conflict = (m: Memory) => m.availability === "待核实";
const stamp = (s: string) =>
  new Date(s).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
export function AssistantPanel({
  model,
  open,
  initialTab,
}: {
  initialTab: number;
  model: ReturnType<typeof usePersonal>;
  open: (id: string) => void;
}) {
  const { data: d, error, change, busy, reload } = model;
  const desk=useContext(Desk);
  const [undo,restore]=useState<Reminder>();
  const [tab, setTab] = useState(initialTab);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [reminderFilter, filterReminders] = useState("全部提醒");
  const [project, pick] = useState("");
  const [note, write] = useState("");
  const [editing, edit] = useState<MemoryDraft & Pick<Personal, "scope" | "version">>();
  const [notice, say] = useState("");
  const [confirm, setConfirm] = useState("");
  if (!d)
    return (
      <p role="status">
        {error || "正在读取我的助理…"} {error && <button onClick={reload}>重试</button>}
      </p>
    );
  const name = (id: string) => d.projects.find((p) => p.id === id)?.name ?? (id ? "历史项目" : "");
  const source = (id: string) => d.projects.flatMap((p) => p.sources).find((s) => s.id === id);
  const active = d.items.filter(usable).sort((a, b) =>
    Number(a.availability === "暂定参考") - Number(b.availability === "暂定参考") ||
    Number(b.confirmed) - Number(a.confirmed) || b.updated.localeCompare(a.updated)
  );
  const question = d.items.find(conflict);
  const reminders = d.reminders.filter((r) => !r.dismissed);
  const visibleReminders = d.reminders
    .filter((r) => reminderFilter === "全部提醒" || reminderStatus(r) === reminderFilter)
    .map(r => validCalendarDay(r.due) ? r : {...r, due: null, estimated: false, overdue: false});
  const receipt = d.notification;
  const locked = d.temporary || d.paused;
  const selected =
    project ||
    active.find((m) => m.kind === "focus" && name(m.project))?.project ||
    d.projects[0]?.id ||
    "";
  function inFilter(m: Memory) {
    switch (filter) {
      case "all": return true;
      case "pending": return conflict(m);
      case "active": return usable(m);
      case "confirmed": return m.confirmed && usable(m);
      case "learned": return !m.confirmed && usable(m);
      case "inactive": return !usable(m) && !conflict(m);
      default: return m.kind === filter;
    }
  }
  const matches = d.items
    .filter((m) => inFilter(m) &&
          [name(m.project), m.text, m.origin, m.reason, m.question, kinds[m.kind]]
            .join(" ")
            .toLowerCase()
            .includes(query.trim().toLowerCase()),
    )
    .sort(
      (a, b) =>
        Number(conflict(b)) - Number(conflict(a)) || Number(usable(b)) - Number(usable(a)) ||
        b.updated.localeCompare(a.updated),
    );
  function manage(category = "all") {
    setQuery("");
    setFilter(category);
    setTab(1);
    edit(undefined);
    say("");
    setConfirm("");
  }
  function modify({ id, project, kind, text, expires, ownership, risks_only }: MemoryDraft) {
    edit({ id, project, kind, text, expires, ownership, risks_only, scope: d!.scope, version: d!.version });
  }
  function basis(m: Memory) {
    return (
      <div className="fd-basis">
        <p>{m.origin} · {stamp(m.updated)} · {m.availability}
          {m.expires && " · 有效至 " + m.expires}
        </p>
        {m.reason && <p>{m.reason.replaceAll("my_display_name", "发件人显示名")}</p>}
        {m.project && <p>{Object.entries(d?.relations?.[m.project] ?? {})
          .map(([label, n]) => label + " " + n).join(" · ")}</p>}
        {m.evidence.map((id) => (
          <button className="source" key={id} onClick={() => open(id)}>
            {source(id)?.subject || "查看原件"} ↗
          </button>
        ))}
        {m.history?.length ? (
          <details>
            <summary>修改记录</summary>
            {m.history.map((h, index) => <p key={index}>{stamp(h.at)} · {h.origin} · {h.text}</p>)}
          </details>
        ) : null}
      </div>
    );
  }
  async function run(action: string, values = {}, success = "已更新") {
    say("");
    setConfirm("");
    if (await change(action, values)) {
      say(success);
      edit(undefined);
      if (action === "gather") write("");
    }
  }
  async function complete(r:Reminder,done:boolean){
    if(!desk?.projects||!d?.tracking_scope)return;
    try{
      await desk.projects("/discovery/task",{method:"POST",body:{scope:d.tracking_scope,id:r.task,done,due:r.due}});
      restore(done?r:undefined);say(done?"已标记完成":"已恢复待办");desk.refresh();
    }catch{say("待办更新失败，请刷新后重试。")}
  }
  function destructive(id: string, label: string, action: () => void) {
    return confirm === id ? (
      <>
        <button className="danger" onClick={action}>
          确认{label}
        </button>
        <button onClick={() => setConfirm("")}>取消</button>
      </>
    ) : (
      <button onClick={() => setConfirm(id)}>{label}</button>
    );
  }
  function editor() {
    if (!editing) return null;
    const { scope, version, ownership = "unknown", risks_only = false, ...values } = editing;
    if (scope !== d!.scope) return null;
    const stale = version !== d!.version;
    const role = values.kind === "role" && values.project ? { ownership, risks_only } : null;
    return (
      <div className="fd-edit">
        <div className="fd-row">
          <select
            aria-label="记忆类型"
            value={editing.kind}
            onChange={(e) => edit({ ...editing, kind: e.target.value as Kind, ownership: undefined, risks_only: undefined })}
          >
            {Object.entries(kinds).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
          <select
            aria-label="关联项目"
            value={editing.project}
            onChange={(e) => edit({ ...editing, project: e.target.value, ownership: undefined, risks_only: undefined })}
          >
            <option value="">所有项目</option>
            {d!.projects.map((g) => (
              <option key={g.id} value={g.id}>
                {g.name}
              </option>
            ))}
          </select>
        </div>
        {role && (
          <div className="fd-row">
            <label>
              项目角色{" "}
              <select
                value={role.ownership}
                onChange={(e) => edit({ ...editing, ownership: e.target.value as Memory["ownership"] })}
              >
                {Object.entries(ownershipLabels).map(([key, label]) => (
                  <option key={key} value={key}>{label}</option>
                ))}
              </select>
            </label>
            <label>
              <input
                type="checkbox"
                checked={role.risks_only}
                onChange={(e) => edit({ ...editing, risks_only: e.target.checked })}
              />{" "}
              只提醒重大风险
            </label>
          </div>
        )}
        <textarea
          aria-label="记忆内容"
          rows={3}
          value={editing.text}
          maxLength={500}
          onChange={(e) => edit({ ...editing, text: e.target.value })}
        />
        <div className="fd-row">
          <label>
            有效至{" "}
            <input
              type="date"
              value={editing.expires || ""}
              onChange={(e) => edit({ ...editing, expires: e.target.value || null })}
            />
          </label>
          <span>留空长期有效</span>
        </div>
        {stale && <p role="alert">资料已更新，请取消后重新核对记忆。</p>}
        <div className="fd-row">
          <button
            className="primary"
            disabled={stale || !editing.text.trim()}
            onClick={() => run("save", { ...values, ...role }, "记忆已保存")}
          >
            保存并确认
          </button>
          <button onClick={() => edit(undefined)}>取消</button>
        </div>
      </div>
    );
  }
  return (
    <section className="fd" aria-label="我的助理">
      <header>
        <div>
          <h2>我的助理</h2>
        </div>
        <button
          disabled={!!busy}
          aria-pressed={d.temporary}
          onClick={() => run(d.temporary ? "normal" : "temporary")}
        >
          {d.temporary ? "启用记忆" : "停用记忆"}
        </button>
      </header>
      <nav aria-label="助理功能">
        {tabs.map((title, i) => (
          <button
            key={title}
            aria-pressed={tab === i}
            onClick={() => {
              setTab(i);
              say("");
              edit(undefined);
              setConfirm("");
            }}
          >
            {title}
            {i === 2 && !d.muted && reminders.length ? " " + reminders.length : ""}
          </button>
        ))}
      </nav>
      {d.temporary && <p>个人记忆已停用。对话历史仍会保留，助理仍可查看项目数据。</p>}
      {d.paused && !d.temporary && (
        <p>
          已暂停学习。对话仍可参考有效记忆，起草时暂停调用项目关系。<button onClick={() => run("resume")}>恢复学习</button>
        </p>
      )}
      {error ? (
        <p role="alert">
          {error} <button onClick={reload}>刷新</button>
        </p>
      ) : (
        <div role="status">{busy ? "正在处理，请稍候…" : notice}</div>
      )}
      <fieldset disabled={!!busy}>
        {tab === 0 && (
          <section className="fd-profile" aria-label="助理对你的了解">
            <div className="fd-row">
              <strong>助理对你的了解</strong>
              <button onClick={() => manage()}>管理记忆</button>
            </div>
            {!locked && <p>{active.length
              ? "有出入时，展开查看依据并纠正，也可以直接在对话中告诉我。"
              : "我还不了解你。可以告诉我怎么称呼你，或说说最近最关心的项目。"}</p>}
            {locked && !active.length && <p>暂无可用的个人记忆。</p>}
            {question && (
              <div className="fd-note">
                {question.question || "有一条信息与已有记忆冲突，需要你核实。"}{" "}
                <button onClick={() => manage("pending")}>核实冲突</button>
              </div>
            )}
            {(Object.keys(kinds) as Kind[]).map((kind) => {
              const group = active.filter((m) => m.kind === kind);
              const m = group[0];
              if (!m) return null;
              return (
                <details key={m.id}>
                  <summary>
                    <span>{kinds[kind]}</span>
                    <span className="fd-preview">
                      {m.project && <b>{name(m.project)} · </b>}
                      {m.availability === "暂定参考" && <em>初步判断 · </em>}
                      {m.text}{roleSettings(m)}
                    </span>
                  </summary>
                  {basis(m)}
                  {editing?.id === m.id ? editor() : (
                    <div className="fd-row">
                      <button onClick={() => modify(m)}>纠正</button>
                      {group.length > 1 && <button onClick={() => manage(kind)}>查看全部{kinds[kind]}</button>}
                    </div>
                  )}
                </details>
              );
            })}
            <div className="fd-row">
              <button disabled={locked} onClick={() => run("analyze", {}, "已重新核对项目邮件")}>
                {d.analysis_at ? "重新分析项目邮件" : "分析项目邮件"}
              </button>
              <span>{d.analysis_at ? "上次分析于 " + stamp(d.analysis_at) : "从项目邮件中了解你的职责和业务关系"}</span>
            </div>
          </section>
        )}
        {tab === 1 && (
          <>
            <div className="fd-row">
              <input
                type="search"
                aria-label="搜索记忆"
                placeholder="搜索记忆、项目或来源"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
              <select aria-label="筛选记忆" value={filter} onChange={(e) => setFilter(e.target.value)}>
                <option value="all">全部记忆</option>
                <option value="pending">待核实</option>
                <option value="active">可用记忆</option>
                <option value="confirmed">本人确认 · 生效中</option>
                <option value="learned">自动学习 · 生效或参考</option>
                <option value="inactive">已停用或失效</option>
                {Object.entries(kinds).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
              <button
                className="primary"
                onClick={() => modify({ id: "", project: "", text: "", kind: "preference" })}
              >
                新增记忆
              </button>
            </div>
            {editing?.id === "" && editor()}
            <details>
              <summary>学习与清除设置</summary>
              <label>
                <input type="checkbox" checked={d.auto ?? true} disabled={locked}
                  onChange={() => run(d.auto === false ? "auto" : "manual")} />{" "}
                根据新项目邮件自动更新画像
              </label>
              <p>为了解你的关注方向，助理只按项目记录近期查看和提问的次数。暂停学习后停止记录。</p>
              <div className="fd-row">
                <label>
                  <input type="checkbox" checked={d.auto_style ?? true} disabled={locked}
                    onChange={() => run(d.auto_style === false ? "auto_style" : "manual_style")} />{" "}
                  从本人新发出的项目邮件中自动学习文风
                </label>
                <button disabled={locked} onClick={() => {
                  manage("style");
                  void run("style", {}, "已分析发件样本");
                }}>学习写作习惯</button>
                {d.sample_count ? <span>已分析 {d.sample_count} 封本人发件</span> : null}
              </div>
              <p>清空后暂停学习并关闭提醒，移除本邮箱的记忆、建议和参考。原件、项目和对话历史保留。</p>
              <div className="fd-row">
                <button onClick={() => run(d.paused ? "resume" : "pause")}>
                  {d.paused ? "恢复学习" : "暂停学习"}
                </button>
                {destructive("clear", "清空助理资料", () => run("clear"))}
              </div>
            </details>
          </>
        )}
        {tab === 1 && matches.map((m) => (
          <article key={m.id}>
            <div className="fd-row">
              <strong>{m.project ? kinds[m.kind] + " · " + name(m.project) : kinds[m.kind]}</strong>
              <span className={conflict(m) ? "pending" : usable(m) ? "active" : ""}>{m.availability}</span>
            </div>
            {editing?.id === m.id ? editor() : (
              <>
                {conflict(m) && m.question && <strong>{m.question}</strong>}
                {m.replaces && d.items.some((r) => r.id === m.replaces) &&
                  <p>原记忆 · {d.items.find((r) => r.id === m.replaces)?.text}</p>}
                <div>{m.text}{roleSettings(m)}</div>
                <small>{m.origin} · 更新于 {stamp(m.updated)}{m.expires && " · 有效至 " + m.expires}</small>
                <details>
                  <summary>查看依据{m.history?.length ? "与修改记录" : ""}</summary>
                  {basis(m)}
                </details>
                <div className="fd-row">
                  {(conflict(m) || m.availability === "暂定参考") && (
                    <button className={conflict(m) ? "primary" : ""} onClick={() => run("accept", { id: m.id })}>
                      {m.text === "申请遗忘" ? "确认遗忘" : m.replaces ? "确认更正" : "确认"}
                    </button>
                  )}
                  {m.text !== "申请遗忘" && <button onClick={() => modify(m)}>修改</button>}
                  {(usable(m) || m.availability === "已停用") && (
                    <button onClick={() => run(m.availability === "已停用" ? "enable" : "disable", { id: m.id })}>
                      {m.availability === "已停用" ? "重新启用" : "停用"}
                    </button>
                  )}
                  {destructive(m.id, conflict(m) ? "忽略" : "遗忘", () => run("forget", { id: m.id }))}
                </div>
              </>
            )}
          </article>
        ))}
        {tab === 1 && !matches.length && <p>没有符合条件的记忆。</p>}
        {tab === 2 && (
          <>
            <div className="fd-note">
              <label>
                <input type="checkbox" checked={!d.muted} onChange={() => run(d.muted ? "unmute" : "mute")} />{" "}
                工作台显示提醒（关闭后同时暂停第三方推送）
              </label>
              <p>
                显示已逾期及未来三天内到期的待办，优先列出你关注或负责的项目。未排期的高优先级待办仅在工作台提示复核，不推送给第三方。
                有日期的待办可导入日历，按北京时间当天 9
                点安排，若已过提醒时间则安排在半小时后，提前 15 分钟提醒。
              </p>
            </div>
            {(!!d.channels?.length || d.channel || receipt) && <div className="fd-note">
              <div className="fd-row">
                <label>第三方提醒{" "}
                  <select value={d.channel || ""} onChange={e => run("channel", { id: e.target.value })}>
                    <option value="">不推送</option>
                    {d.channel && !d.channels?.includes(d.channel) &&
                      <option disabled value={d.channel}>{robotName(d.channel)}（配置不可用）</option>}
                    {d.channels?.map(key => <option key={key} value={key}>{robotName(key)}</option>)}
                  </select>
                </label>
                {d.channel && <label>推送频率{" "}
                  <select value={d.delivery ?? "daily"} onChange={e => run("delivery", { id: e.target.value })}>
                    <option value="daily">仅每日汇总</option>
                    <option value="urgent">汇总后加推新增高优先级</option>
                    <option value="overdue">汇总后加推新增逾期</option>
                    <option value="both">汇总后加推新增高优先级和逾期</option>
                  </select>
                </label>}
              </div>
              <p>自动跟踪期间，北京时间每天 9 点后汇总一次。仅推送数量，不含项目名和正文。预估日期不触发逾期加推。</p>
              {d.channel && (d.muted || d.temporary) && <p>推送已暂停，需启用记忆并打开工作台提醒。</p>}
              {receipt && <p>
                上次推送 · {receipt.day} {receipt.clock} · {robotName(receipt.channel)} · {receipt.incremental ? "加推" : "汇总"}
                {receipt.count && " " + receipt.count + " 项"} · {receipt.result}
                {receipt.result !== "机器人已接收" && "。为防重复，当天不自动重试本次推送。"}
              </p>}
            </div>}
            {!!d.reminders.length && <div className="fd-row">
              <select aria-label="筛选提醒" value={reminderFilter} onChange={e => filterReminders(e.target.value)}>
                {["全部提醒", "待处理", "稍后提醒", "已处理提醒"].map(s => <option key={s}>{s}</option>)}
              </select>
              <span>忽略仅处理本次提醒，待办仍保留。</span>
            </div>}
            {undo&&<button type="button" onClick={()=>void complete(undo,false)}>撤销完成 · {undo.project}</button>}
            {visibleReminders.map((r) => (
              <article key={r.id}>
                <div className="fd-row">
                  <strong>{r.project}</strong>
                  {r.high && <span className="pending">高优先级</span>}
                  <span className={r.overdue && !r.dismissed ? "pending" : ""}>
                    {r.due ? (r.estimated ? "预估 " : "到期 ") + r.due : "未排期 · 建议复核"}
                    {r.overdue && " · 已逾期"}
                    {" · " + reminderStatus(r)}
                    {r.dismissed && r.snooze && " · " + r.snooze.slice(5,16).replace("T"," ")}
                  </span>
                </div>
                <div>{r.text}</div>
                <p>{r.role || "项目提醒，个人分工待核实"}</p>
                <div className="fd-row">
                  {desk&&d.tracking_scope&&r.task&&<>
                    <button onClick={()=>desk.ask({scope:d.tracking_scope!,group:r.group,source:r.source,task:r.task,label:r.project+" · "+r.text})}>交给 Frontdesk</button>
                    <button onClick={()=>void complete(r,true)}>完成</button>
                    {!locked && <button onClick={() => {
                      manage();
                      modify(active.find((m) => m.kind === "role" && m.project === r.group)
                        ?? { id: "", kind: "role", project: r.group, text: "" });
                    }}>填写我的分工</button>}
                  </>}
                  {!r.dismissed && <button onClick={() => run("snooze", { id: r.id }, "已延后两小时")}>两小时后提醒</button>}
                  {r.source && <button onClick={() => open(r.source)}>查看原件 ↗</button>}
                  {r.due && <a href={calendar(r, r.due)} download={"MailHub-" + r.due + ".ics"}>
                    导入日历
                  </a>}
                  <button onClick={() => run(r.dismissed ? "restore" : "dismiss", { id: r.id })}>
                    {r.dismissed ? "恢复" : "忽略本次"}
                  </button>
                </div>
              </article>
            ))}
            {!d.reminders.length && <p>暂无近期到期或需要复核的待办。</p>}
            {!!d.reminders.length && !visibleReminders.length && <p>没有符合条件的提醒。</p>}
          </>
        )}
        {tab === 3 && (
          <>
            {selected&&(d.research_available||d.subscriptions?.includes(selected))&&<div className="fd-note">
              <label><input type="checkbox" disabled={locked} checked={!!d.subscriptions?.includes(selected)} onChange={()=>run(d.subscriptions?.includes(selected)?"unsubscribe":"subscribe",{project:selected})}/>自动跟踪期间每天为此项目搜集一次已配置的资料</label>
              {d.research_status?.[selected]&&<p>{d.research_status[selected].day} · {errors[d.research_status[selected].result]||d.research_status[selected].result}</p>}
            </div>}
            <div className="fd-note">
              <label>
                选择项目{" "}
                <select value={selected} onChange={(e) => pick(e.target.value)}>
                  {d.projects.map((g) => (
                    <option key={g.id} value={g.id}>
                      {g.name}
                    </option>
                  ))}
                </select>
              </label>
              <p>
                按需分析补充资料及{isHosted() ? "服务端" : "本机"}已配置的知识库和公开网页，相关摘录会交给当前模型。项目内容不会发送给网页。
              </p>
              <textarea
                aria-label="补充资料"
                value={note}
                placeholder="粘贴知识库摘录或其他参考资料（最多 500 字）"
                rows={3}
                maxLength={500}
                onChange={(e) => write(e.target.value)}
              />
              <div className="fd-row">
                <button
                  className="primary"
                  disabled={locked || !selected}
                  onClick={() => run("gather", { project: selected, text: note }, "已更新所选项目参考")}
                >
                  搜集参考
                </button>
                {!!d.references.length &&
                  destructive("references", "清除全部参考", () => run("clear_references"))}
              </div>
            </div>
            {d.references
              .filter((r) => r.project === selected)
              .map((r, i) => (
                <article key={i}>
                  <strong>
                    {r.url ? (
                      <a href={r.url} target="_blank" rel="noreferrer">
                        {r.title} ↗
                      </a>
                    ) : (
                      r.title
                    )}
                  </strong>
                  <p>
                    {r.source} · 采集于 {stamp(r.at)}
                    {r.date_label && <> · {r.date_label} {r.source_date}</>}
                  </p>
                  {r.reliability && <small>{r.reliability} · {r.reliability_reason}</small>}
                  <div>{r.summary}</div>
                  <blockquote>{r.quote}</blockquote>
                  {r.manual && r.id && destructive("ref-" + r.id, "移除手动摘录", () => run("remove_reference", { id: r.id }, "手动摘录已移除"))}
                </article>
              ))}
            {!d.references.some((r) => r.project === selected) && (
              <p>当前项目暂无外部参考。参考内容不会修改项目进度。</p>
            )}
          </>
        )}
      </fieldset>
    </section>
  );
}
