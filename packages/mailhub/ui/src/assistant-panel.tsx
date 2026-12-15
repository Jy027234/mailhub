import { useEffect, useState, useRef } from "react";
import "./assistant-panel.css";

const kinds = {
  identity: "身份",
  role: "项目职责",
  focus: "重点关注",
  style: "写作习惯",
  preference: "个人偏好",
};
type Kind = keyof typeof kinds;
interface Memory {
  id: string;
  availability: string;
  expires?: string | null;
  disabled?: boolean;
  kind: Kind;
  text: string;
  confirmed: boolean;
  project: string;
  origin: string;
  reason: string;
  replaces: string;
  evidence: string[];
  updated: string;
}
interface Reminder {
  id: string;
  project: string;
  due: string;
  text: string;
  role: string;
  estimated: boolean;
  source: string;
  dismissed: boolean;
}
interface Personal {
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
  reference_empty: "请提供资料或在本机配置知识库或公开来源。",
  reference_no_match: "资料中没有找到可核对的相关内容，已保留已有参考。",
  reference_unavailable: "无法读取配置的资料来源，请检查本机目录或网络。",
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

function calendar(r: Reminder) {
  const escape = (s: string) =>
    s
      .replace(/\\/g, "\\\\")
      .replace(/\r?\n|\r/g, "\\n")
      .replace(/[,;]/g, "\\$&");
  const date = r.due.replaceAll("-", "");
  const title = escape((r.estimated ? "[预估] " : "") + r.project + " · " + r.text);
  const stamp = new Date().toISOString().replace(/[-:]/g, "").split(".")[0] + "Z";
  const lines = [
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    "PRODID:-//MailHub//Frontdesk//ZH",
    "BEGIN:VEVENT",
    "UID:" + r.id + "@mailhub.local",
    "DTSTAMP:" + stamp,
    "DTSTART:" + date + "T010000Z",
    "DURATION:PT30M",
    "SUMMARY:" + title,
    "BEGIN:VALARM",
    "ACTION:DISPLAY",
    "DESCRIPTION:" + title,
    "TRIGGER:-PT15M",
    "END:VALARM",
    "END:VEVENT",
    "END:VCALENDAR",
    "",
  ];
  return "data:text/calendar;charset=utf-8," + encodeURIComponent(lines.join("\r\n"));
}
const tabs = ["身份与职责", "记忆", "提醒", "项目参考"] as const;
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
  const [tab, setTab] = useState(initialTab);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [project, pick] = useState("");
  const [note, write] = useState("");
  const [editing, edit] = useState<Pick<Memory, "id" | "kind" | "project" | "text" | "expires">>();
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
  const pending = d.items.filter((m) => !m.confirmed);
  const active = d.items.filter((m) => m.availability === "已确认");
  const reminders = d.reminders.filter((r) => !r.dismissed);
  const locked = d.temporary || d.paused;
  const selected =
    project ||
    d.items.find((m) => m.availability === "已确认" && m.kind === "focus" && name(m.project))?.project ||
    d.projects[0]?.id ||
    "";
  const matches = d.items
    .filter((m) =>
      tab === 0
        ? ["role", "identity", "focus"].includes(m.kind)
        : (filter === "all" ||
            (filter === "pending" ? !m.confirmed : filter === "active" ? m.confirmed : m.kind === filter)) &&
          [name(m.project), m.text, m.reason, kinds[m.kind]]
            .join(" ")
            .toLowerCase()
            .includes(query.trim().toLowerCase()),
    )
    .sort(
      (a, b) =>
        Number(a.confirmed) - Number(b.confirmed) ||
        Number(b.kind === "identity") - Number(a.kind === "identity"),
    );
  async function run(action: string, values = {}, success = "已更新") {
    say("");
    setConfirm("");
    if (await change(action, values)) {
      say(success);
      edit(undefined);
      if (action === "gather") write("");
    }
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
    return (
      <div className="fd-edit">
        <div className="fd-row">
          <select
            aria-label="记忆类型"
            value={editing.kind}
            onChange={(e) => edit({ ...editing, kind: e.target.value as Kind })}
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
            onChange={(e) => edit({ ...editing, project: e.target.value })}
          >
            <option value="">所有项目</option>
            {d!.projects.map((g) => (
              <option key={g.id} value={g.id}>
                {g.name}
              </option>
            ))}
          </select>
        </div>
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
        <div className="fd-row">
          <button
            className="primary"
            disabled={!editing.text.trim()}
            onClick={() => run("save", editing, "记忆已保存")}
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
          <p>
            {d.temporary ? 0 : active.length} 条记忆生效 · {pending.length} 条待确认
          </p>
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
            {i === 2 && reminders.length ? " " + reminders.length : ""}
          </button>
        ))}
      </nav>
      {d.temporary && <p>个人记忆已停用。对话历史仍会保留，助理仍可查看项目数据。</p>}
      {d.paused && !d.temporary && (
        <p>
          已暂停学习。已确认的记忆仍可使用。<button onClick={() => run("resume")}>恢复学习</button>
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
          <div className="fd-note">
            <div className="fd-row">
              <strong>{d.projects.length} 个项目</strong>
              <span>{d.analysis_at ? "更新于 " + stamp(d.analysis_at) : "根据项目原件识别"}</span>
              <button
                className="primary"
                disabled={locked}
                onClick={() => run("analyze", {}, "已重新核对项目邮件")}
              >
                {d.analysis_at ? "重新识别" : "识别身份与职责"}
              </button>
            </div>
            <p>职责建议经你确认后生效。抄送仅表示知情。</p>
            <label>
              <input
                type="checkbox"
                checked={d.auto}
                disabled={locked}
                onChange={() => run(d.auto ? "manual" : "auto")}
              />{" "}
              新项目邮件到达后自动更新建议
            </label>
          </div>
        )}
        {tab === 1 && (
          <>
            <div className="fd-row">
              <input
                type="search"
                aria-label="搜索记忆"
                placeholder="搜索记忆或项目"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
              <select aria-label="筛选记忆" value={filter} onChange={(e) => setFilter(e.target.value)}>
                <option value="all">全部记忆</option>
                <option value="pending">待确认</option>
                <option value="active">已确认</option>
                {Object.entries(kinds).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
              <button
                className="primary"
                onClick={() => edit({ id: "", project: "", text: "", kind: "preference" })}
              >
                新增记忆
              </button>
            </div>
            {editing?.id === "" && editor()}
            <div className="fd-row">
              <button
                disabled={locked}
                onClick={() => {
                  setQuery("");
                  setFilter("style");
                  void run("style", {}, "已分析发件样本，请核对写作建议");
                }}
              >
                学习写作习惯
              </button>
              <span>
                {d.sample_count ? "已分析 " + d.sample_count + " 封本人发件" : "仅分析项目中本人已发送的邮件"}
              </span>
            </div>
            <details>
              <summary>学习与清除设置</summary>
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
        {tab < 2 &&
          matches.map((m) => (
            <article key={m.id}>
              <div className="fd-row">
                <strong>{m.project ? kinds[m.kind] + " · " + name(m.project) : kinds[m.kind]}</strong>
                <span className={m.confirmed ? "active" : "pending"}>{m.availability}</span>
              </div>
              {editing?.id === m.id ? (
                editor()
              ) : (
                <>
                  {m.replaces && <p>原记忆 · {d.items.find((r) => r.id === m.replaces)?.text}</p>}
                  <div>{m.text}</div>
                  {m.reason && <p>{m.reason.replaceAll("my_display_name", "发件人显示名")}</p>}
                  <div className="fd-row">
                    <span>
                      {m.origin} · {stamp(m.updated)}
                      {m.expires && " · 有效至 " + m.expires}
                    </span>
                    {m.project && (
                      <span>
                        {Object.entries(d.relations?.[m.project] ?? {})
                          .map(([label, n]) => label + " " + n)
                          .join(" · ")}
                      </span>
                    )}
                    {m.evidence.length > 0 && (
                      <details>
                        <summary>查看依据 · {m.evidence.length}</summary>
                        {m.evidence.map((id) => (
                          <button className="source" key={id} onClick={() => open(id)}>
                            {source(id)?.subject || "查看原件"} ↗
                          </button>
                        ))}
                      </details>
                    )}
                  </div>
                  <div className="fd-row">
                    {!m.confirmed && (
                      <button className="primary" onClick={() => run("accept", { id: m.id })}>
                        {m.text === "申请遗忘" ? "确认遗忘" : m.replaces ? "确认更正" : "确认"}
                      </button>
                    )}
                    {m.text !== "申请遗忘" && (
                      <button
                        onClick={() =>
                          edit({
                            id: m.id,
                            project: m.project,
                            kind: m.kind,
                            text: m.text,
                            expires: m.expires,
                          })
                        }
                      >
                        修改
                      </button>
                    )}
                    {m.confirmed && (
                      <button onClick={() => run(m.disabled ? "enable" : "disable", { id: m.id })}>
                        {m.disabled ? "重新启用" : "停用"}
                      </button>
                    )}
                    {destructive(m.id, m.confirmed ? "遗忘" : "忽略", () => run("forget", { id: m.id }))}
                  </div>
                </>
              )}
            </article>
          ))}
        {tab < 2 && !matches.length && (
          <p>{tab === 0 ? "暂无职责建议。可以识别项目邮件，或在对话中介绍自己。" : "没有符合条件的记忆。"}</p>
        )}
        {tab === 2 && (
          <>
            <div className="fd-note">
              <label>
                <input type="checkbox" checked={!d.muted} onChange={() => run(d.muted ? "unmute" : "mute")} />{" "}
                工作台显示提醒
              </label>
              <p>
                显示已逾期及未来三天的项目待办，优先列出已确认关注或职责的项目。导入日历后，按北京时间当天 9
                点安排，提前 15 分钟提醒。
              </p>
            </div>
            {d.reminders.map((r) => (
              <article key={r.id}>
                <div className="fd-row">
                  <strong>{r.project}</strong>
                  <span>
                    {r.estimated ? "预估 " : "到期 "}
                    {r.due}
                    {r.dismissed ? " · 已忽略" : ""}
                  </span>
                </div>
                <div>{r.text}</div>
                <p>{r.role || "项目提醒，个人分工待核实"}</p>
                <div className="fd-row">
                  {r.source && <button onClick={() => open(r.source)}>查看原件 ↗</button>}
                  <a href={calendar(r)} download={"MailHub-" + r.due + ".ics"}>
                    导入日历
                  </a>
                  <button onClick={() => run(r.dismissed ? "restore" : "dismiss", { id: r.id })}>
                    {r.dismissed ? "恢复" : "忽略本次"}
                  </button>
                </div>
              </article>
            ))}
            {!d.reminders.length && <p>近期没有到期待办。</p>}
          </>
        )}
        {tab === 3 && (
          <>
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
                按需分析补充资料及本机已配置的知识库和公开网页，相关摘录会交给当前模型。项目内容不会发送给网页。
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
                    {r.source} · {stamp(r.at)}
                  </p>
                  <div>{r.summary}</div>
                  <blockquote>{r.quote}</blockquote>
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
