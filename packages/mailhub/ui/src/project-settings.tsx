import { isHosted } from "./hosted-account.js";
import { useId, useRef, useState } from "react";
import type { FormEvent } from "react";

import "./project-settings.css";

export const projectKinds = { plan: "计划变更", risk: "风险提示", progress: "进展", done: "完成", cancelled: "取消" };
interface ProjectAgent {
  responsibility: string;
  kinds: (keyof typeof projectKinds)[];
  include_attachments: boolean;
  cadence: "manual" | "day" | "week";
  report_time: string;
}

export interface ProjectSpec {
  code: string;
  name: string;
  alias: string;
  owner: string;
  readers: string[];
  reviewers: string[];
  agent?: ProjectAgent;
}

interface ProjectMailbox {
  email_address: string;
  imap_host: string;
  auto_sync: boolean;
  connected: boolean;
}

interface ProjectSettingsProps {
  account: ProjectMailbox | null;
  projects: ProjectSpec[];
  selectedCode?: string;
  onChange: (path: string, body: unknown) => Promise<boolean>;
  onClose: () => void;
}

const CONSUMER_DOMAINS: Readonly<Record<string, string>> = {
  "163.com": "163.com",
  "126.com": "126.com",
  "yeah.net": "yeah.net",
  "gmail.com": "gmail.com",
  "googlemail.com": "gmail.com",
  "qq.com": "qq.com",
  "foxmail.com": "qq.com",
};
const PROJECT_CODE = /^[A-Z0-9][A-Z0-9_-]{1,39}$/;
const SUBJECT_ID = /^[0-9A-Za-z@._:-]{1,128}$/;
const DNS_LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i;
const NEW_PROJECT = "/new";
const PRIMARY = "resume-screening__button resume-screening__button--primary";
const SECONDARY = "resume-screening__button resume-screening__button--secondary";
const QUIET = "resume-screening__button resume-screening__button--quiet";

function field(data: FormData, name: string): string {
  return String(data.get(name) ?? "").trim();
}

function subjects(value: string): string[] {
  return [...new Set(value.split(/[,，]/).map((item) => item.trim()).filter(Boolean))];
}

export function ProjectSettings({ account, projects, selectedCode, onChange, onClose }: ProjectSettingsProps) {
  const titleId = useId();
  const [working, setWorking] = useState<string | null>(null);
  const [requestError, setRequestError] = useState("");
  const pending = useRef(false);

  async function change(path: string, body: unknown, failure: string): Promise<boolean> {
    if (pending.current) return false;
    pending.current = true;
    setWorking(path);
    setRequestError("");
    try {
      if (await onChange(path, body)) return true;
      setRequestError(failure);
      return false;
    } catch {
      setRequestError(failure);
      return false;
    } finally {
      pending.current = false;
      setWorking(null);
    }
  }

  const mailboxKey = account ? `${account.email_address}:${account.connected}:${account.imap_host}` : "no-mailbox";
  return (
    <section className="project-settings" aria-labelledby={titleId} aria-busy={working !== null}>
      <header className="project-settings__heading">
        <h2 id={titleId}>项目跟踪设置</h2>
        <button type="button" className={QUIET} onClick={onClose} disabled={working !== null}>关闭设置</button>
      </header>
      <MailboxSettings key={mailboxKey} account={account} working={working} change={change} />
      {account?.connected ? (
        <ProjectEditor key={"project:" + mailboxKey} projects={projects} selectedCode={selectedCode} working={working} change={change} />
      ) : (
        <section className="project-settings__section">
          <h3>项目设置</h3>
          <p className="project-settings__hint">连接专用邮箱后即可创建或编辑项目。</p>
        </section>
      )}
      {requestError ? <p className="project-settings__error" role="alert">{requestError}</p> : null}
    </section>
  );
}

type Change = (path: string, body: unknown, failure: string) => Promise<boolean>;

function MailboxSettings({ account, working, change }: {
  account: ProjectMailbox | null;
  working: string | null;
  change: Change;
}) {
  const [confirmDisconnect, setConfirmDisconnect] = useState(false);
  const [email, setEmail] = useState(account?.email_address ?? "");
  const [validation, setValidation] = useState("");
  const domain = email.trim().toLowerCase().split("@").at(-1) ?? "";
  const provider = Object.hasOwn(CONSUMER_DOMAINS, domain) ? CONSUMER_DOMAINS[domain] : "";
  const busy = working !== null;

  async function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (account?.connected) return;
    const form = event.currentTarget;
    const data = new FormData(form);
    const address = field(data, "email_address");
    const authorizationCode = field(data, "authorization_code");
    const host = provider ? `imap.${provider}` : field(data, "imap_host").toLowerCase().replace(/\.$/, "");
    if (!address || !authorizationCode) {
      setValidation("请填写邮箱地址和邮箱授权码。");
      return;
    }
    if (!provider && (host.length > 253 || !host.includes(".") || !host.split(".").every((label) => DNS_LABEL.test(label)))) {
      setValidation("请填写完整 IMAP 服务器域名，例如 imap.example.com。");
      return;
    }
    setValidation("");
    const secret = form.elements.namedItem("authorization_code") as HTMLInputElement;
    secret.value = "";
    await change("/connect", {
      email_address: address,
      authorization_code: authorizationCode,
      imap_host: host,
      auto_sync: data.has("auto_sync"),
    }, "邮箱连接未保存。请核对连接信息后重新输入授权码。");
  }

  return (
    <section className="project-settings__section">
      <div className="project-settings__section-heading">
        <h3>专用项目邮箱</h3>
        <span className={`project-settings__status${account?.connected ? " is-connected" : ""}`}>
          {account?.connected ? "已连接" : "待连接"}
        </span>
      </div>
      <p className="project-settings__hint">仅读取收件箱。通过项目编号、别名、回复关系或手工认领确定归属后，按各项目设置将邮件内容交给模型分析。系统会过滤常见敏感内容，请只接收获准处理的项目邮件。</p>
      {account?.connected ? (
        <>
          <div className="project-settings__account">
            <strong>{account.email_address}</strong>
            <span>{account.imap_host} · SSL 993</span>
          </div>
          <label className="project-settings__check">
            <input type="checkbox" checked={account.auto_sync} disabled={busy || confirmDisconnect}
              onChange={(event) => void change("/automation", { auto_sync: event.currentTarget.checked }, "自动同步设置未保存。请重试。")} />
            每 5 分钟自动同步
          </label>
          {!confirmDisconnect ? (
            <div className="project-settings__actions">
              <button type="button" className={QUIET} onClick={() => setConfirmDisconnect(true)} disabled={busy}>解除授权</button>
              <p className="project-settings__hint">更换邮箱或更新授权码前，请先解除当前邮箱授权。</p>
            </div>
          ) : null}
        </>
      ) : null}
      {confirmDisconnect ? (
        <div className="project-settings__confirmation">
          <p>解除 {account?.email_address} 的授权将停止读取和自动同步。连接其他邮箱后，各邮箱的项目和处理历史彼此隔离。</p>
          <div className="project-settings__actions">
            <button type="button" className={SECONDARY} disabled={busy}
              onClick={async () => {
                if (await change("/disconnect", {}, "未能解除邮箱授权。请重试。")) setConfirmDisconnect(false);
              }}>
              {working === "/disconnect" ? "正在解除…" : "确认解除授权"}
            </button>
            <button type="button" className={QUIET} onClick={() => setConfirmDisconnect(false)} disabled={busy}>取消</button>
          </div>
        </div>
      ) : null}
      {!account?.connected ? (
        <form onSubmit={connect} className="project-settings__form" aria-label="连接专用邮箱">
          <fieldset disabled={busy}>
            <div className="project-settings__grid">
              <label className="project-settings__field">
                邮箱地址
                <input type="email" name="email_address" value={email} maxLength={254} required
                  onChange={(event) => setEmail(event.target.value)} />
              </label>
              <label className="project-settings__field">
                邮箱授权码
                <input type="password" name="authorization_code" autoComplete="new-password" maxLength={512} required />
              </label>
            </div>
            <p className="project-settings__hint">使用邮箱服务商生成的 IMAP 授权码。连接使用 SSL 993。</p>
            {provider ? (
              <p className="project-settings__hint">已匹配服务器 imap.{provider}</p>
            ) : email.includes("@") ? (
              <label className="project-settings__field">
                IMAP 服务器
                <input type="text" name="imap_host" placeholder="imap.example.com"
                  autoComplete="off" autoCapitalize="none" spellCheck={false} maxLength={253} required />
              </label>
            ) : null}
            <label className="project-settings__check">
              <input type="checkbox" name="auto_sync" defaultChecked={account?.auto_sync ?? false} />
              每 5 分钟自动同步
            </label>
            {validation ? <p className="project-settings__error" role="alert">{validation}</p> : null}
            <div className="project-settings__actions">
              <button type="submit" className={PRIMARY}>{working === "/connect" ? "正在连接…" : "连接专用邮箱"}</button>
            </div>
          </fieldset>
        </form>
      ) : null}
    </section>
  );
}

function AgentFields({ agent }: { agent?: ProjectAgent }) {
  const [cadence, setCadence] = useState(agent?.cadence ?? "manual");
  return <details className="project-settings__details">
    <summary>项目 Agent 职责与汇报</summary>
    <div className="project-settings__agent">
      <label className="project-settings__field">
        Agent 职责
        <textarea name="responsibility" rows={2} maxLength={300} defaultValue={agent?.responsibility}
          placeholder="例如，重点跟踪设备验收、交期变化和供应商延期风险" />
      </label>
      <p className="project-settings__hint">职责会随本项目邮件交给模型，请勿填写敏感信息。留空时按下方范围分析。</p>
      <fieldset>
        <legend>跟踪范围</legend>
        <div className="project-settings__actions">
          {(Object.keys(projectKinds) as ProjectAgent["kinds"]).map(kind => (
            <label key={kind} className="project-settings__check">
              <input type="checkbox" name="kinds" value={kind} defaultChecked={agent?.kinds.includes(kind) ?? true} />
              {projectKinds[kind]}
            </label>
          ))}
        </div>
      </fieldset>
      <label className="project-settings__check">
        <input type="checkbox" name="include_attachments" defaultChecked={agent?.include_attachments ?? true} />
        将附件提取文本交给模型分析
      </label>
      <p className="project-settings__hint">仅影响后续分析。附件仍在{isHosted() ? "服务端" : "本机"}用于归属和敏感内容检查。建议需经人工确认，历史记录保留。</p>
      <div className="project-settings__grid">
        <label className="project-settings__field">
          汇报节奏
          <select name="cadence" value={cadence} onChange={event => setCadence(event.target.value as ProjectAgent["cadence"])}>
            <option value="manual">仅手动查看</option>
            <option value="day">每日生成日报</option>
            <option value="week">每周五生成周报</option>
          </select>
        </label>
        {cadence !== "manual" && <label className="project-settings__field">
          生成时间（北京时间）
          <input name="report_time" type="time" required defaultValue={agent?.report_time ?? "18:00"} />
        </label>}
      </div>
      {cadence !== "manual" && <p className="project-settings__hint">{isHosted() ? "工作台" : "本机服务"}运行时定时汇总已确认事项，只保留最新一期，不自动发信。邮件同步需单独开启。</p>}
    </div>
  </details>;
}

function ProjectEditor({ projects, selectedCode, working, change }: {
  projects: ProjectSpec[];
  selectedCode?: string;
  working: string | null;
  change: Change;
}) {
  const [selected, setSelected] = useState(projects.length ? selectedCode ?? "" : NEW_PROJECT);
  const [validation, setValidation] = useState("");
  const selectedProject = projects.find((project) => project.code === selected);

  async function saveProject(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const kinds = data.getAll("kinds") as ProjectAgent["kinds"];
    if (!kinds.length) {
      setValidation("请在项目 Agent 设置中至少选择一种跟踪范围。");
      return;
    }
    const project: ProjectSpec = {
      code: selectedProject?.code ?? field(data, "code").toUpperCase(),
      name: field(data, "name"),
      owner: field(data, "owner"),
      alias: field(data, "alias"),
      readers: subjects(field(data, "readers")),
      reviewers: subjects(field(data, "reviewers")),
      agent: {
        responsibility: field(data, "responsibility"),
        kinds,
        include_attachments: data.has("include_attachments"),
        cadence: field(data, "cadence") as ProjectAgent["cadence"],
        report_time: field(data, "report_time") || selectedProject?.agent?.report_time || "18:00",
      },
    };
    if (!PROJECT_CODE.test(project.code)) {
      setValidation("项目编号应为 2–40 个字符，以字母或数字开头，可包含字母、数字、下划线和连字符。");
      return;
    }
    if (!selectedProject && projects.some((item) => item.code === project.code)) {
      setValidation("该项目编号已存在。请在列表中选择该项目进行编辑。");
      return;
    }
    if (!project.name || [...project.name].length > 80 || [...project.owner].length > 60) {
      setValidation("请填写不超过 80 个字符的项目名称。负责人不得超过 60 个字符。");
      return;
    }
    if ([...project.readers, ...project.reviewers].some((item) => !SUBJECT_ID.test(item))) {
      setValidation("请检查读者和审核者的主体 ID，每项最多 128 个字符，并用逗号分隔。");
      return;
    }
    setValidation("");
    if (await change("/configure", project, "项目设置未保存。请核对填写内容后重试。")) {
      setSelected("");
    }
  }

  return (
    <section className="project-settings__section">
      <h3>项目设置</h3>
      <label className="project-settings__field">
        选择项目
        <select value={selected} disabled={working !== null}
          onChange={(event) => { setSelected(event.target.value); setValidation(""); }}>
          <option value="">请选择要编辑的项目</option>
          <option value={NEW_PROJECT}>新建项目</option>
          {projects.map((project) => <option key={project.code} value={project.code}>{project.code} · {project.name}</option>)}
        </select>
      </label>
      {selected === NEW_PROJECT || selectedProject ? (
        <form key={selected} onSubmit={saveProject} className="project-settings__form" aria-label={selectedProject ? "编辑项目" : "新建项目"}>
          <fieldset disabled={working !== null}>
            <div className="project-settings__grid">
              <label className="project-settings__field">
                项目编号
                <input name="code" defaultValue={selectedProject?.code} placeholder="PRJ-01" maxLength={40}
                  readOnly={Boolean(selectedProject)} autoCapitalize="characters" spellCheck={false} required />
              </label>
              <label className="project-settings__field">
                项目名称
                <input name="name" defaultValue={selectedProject?.name} maxLength={80} required />
              </label>
            </div>
            <AgentFields agent={selectedProject?.agent} />
            <details className="project-settings__details">
              <summary>负责人、别名与访问权限</summary>
              <div className="project-settings__grid">
                <label className="project-settings__field">
                  项目负责人
                  <input name="owner" defaultValue={selectedProject?.owner} maxLength={60} />
                </label>
                <label className="project-settings__field">
                  项目别名邮箱
                  <input type="email" name="alias" defaultValue={selectedProject?.alias} maxLength={254} />
                </label>
                <label className="project-settings__field">
                  读者主体 ID
                  <input name="readers" defaultValue={selectedProject?.readers.join(", ")} spellCheck={false} />
                </label>
                <label className="project-settings__field">
                  审核者主体 ID
                  <input name="reviewers" defaultValue={selectedProject?.reviewers.join(", ")} spellCheck={false} />
                </label>
              </div>
              <p className="project-settings__hint">多个 ID 用逗号分隔。读者只能查看已确认报告，审核者可以查看原件并审批。两项留空时仅{isHosted() ? "工作台" : "本机"}管理员可以访问。</p>
            </details>
            {validation ? <p className="project-settings__error" role="alert">{validation}</p> : null}
            <div className="project-settings__actions">
              <button type="submit" className={PRIMARY}>
                {working === "/configure" ? "正在保存…" : selectedProject ? "保存项目变更" : "创建项目"}
              </button>
              <button type="button" className={QUIET} onClick={() => { setSelected(""); setValidation(""); }}>取消</button>
            </div>
          </fieldset>
        </form>
      ) : null}
    </section>
  );
}
