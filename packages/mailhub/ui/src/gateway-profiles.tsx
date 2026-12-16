import { isHosted } from "./hosted-account.js";
import { useEffect, useState } from "react";
import type { ResumeScreeningGateway, WorkspaceRequest } from "./resume-screening.js";
import "./gateway-profiles.css";

interface Profile {
  id: string;
  name: string;
  model: string;
  base_url: string;
  current: boolean;
}
const purposes = [
  ["chat", "对话"],
  ["analysis", "邮件分析"],
  ["writing", "邮件写作"],
  ["projects", "项目分析"],
  ["screening", "简历筛选"],
] as const;
type Assignments = Partial<Record<typeof purposes[number][0], string>>;
interface ProfileResponse {
  profiles: Profile[];
  assignments?: Assignments;
}
interface Props {
  request: WorkspaceRequest;
  gateway: ResumeScreeningGateway;
  onUpdated: () => Promise<void>;
  onUnauthorized: () => void;
}
const endpoint = "/gateway/profiles";
const blank = { id: "", name: "", model: "", base_url: "", current: false };
const link = "resume-screening__link-button";
const errors: Record<string, string> = {
  model_gateway_key_required: "请输入此地址对应的密钥。",
  model_gateway_url_invalid: isHosted() ? "请输入公开的 HTTPS 基础地址。地址中不能包含账号、密码或查询参数。" : "请输入 HTTPS 基础地址，本机可用 HTTP。地址中不能包含账号、密码或查询参数。",
  model_gateway_auth_failed: "认证失败，请检查密钥和模型权限。",
  model_gateway_model_invalid: "请检查模型 ID 和访问权限。",
  model_gateway_endpoint_not_found: "找不到接口，请核对基础地址和模型 ID。",
  model_gateway_rate_limited: "服务请求过多，请稍后再试。",
  model_gateway_unreachable: "无法连接，请检查网络和基础地址。",
  model_gateway_profiles_changed: "配置已变化，请重新打开设置。",
  model_gateway_profile_missing: "配置已删除，请重新打开设置。",
  model_gateway_profile_in_use: "请先在「按用途选择模型」中移除此模型的绑定。",
  screening_job_active: "简历筛选正在运行，请在结束后修改模型。",
  project_sync_active: "项目同步正在运行，请在结束后修改模型。",
};

export function GatewayProfiles({ request, gateway, onUpdated, onUnauthorized }: Props) {
  const [items, setItems] = useState<Profile[]>();
  const [assignments, setAssignments] = useState<Assignments>({});
  const [pending, setPending] = useState<Assignments>();
  const [draft, setDraft] = useState<Profile>();
  const [key, setKey] = useState("");
  const [deleting, setDeleting] = useState("");
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const original = items?.find(item => item.id === draft?.id);
  const current = items?.find(item => item.current);
  const needsKey = !original || original.base_url !== draft?.base_url.trim();

  useEffect(() => {
    let live = true;
    setError("");
    request<ProfileResponse>(endpoint).then(({ profiles, assignments }) => {
      if (!live) return;
      setItems(profiles);
      setAssignments(assignments ?? {});
      if (!profiles.length) setDraft(blank);
    }).catch(e => {
      if (!live) return;
      if (e?.status === 401) onUnauthorized();
      else setError("无法读取模型配置。");
    });
    return () => { live = false; };
  }, [request, onUnauthorized, retry]);

  function edit(profile?: Profile) {
    setDraft(profile);
    setPending(undefined);
    setKey("");
    setDeleting("");
    setError("");
    setNotice("");
  }

  async function run(action: "save" | "activate" | "check" | "delete" | "assign", profile: Profile = blank) {
    setBusy(action);
    setError("");
    setNotice("");
    setKey("");
    const path = endpoint + "/" + encodeURIComponent(profile.id);
    try {
      let result: ProfileResponse;
      if (action === "assign") {
        result = await request("/gateway/assignments", { method: "POST", body: { assignments: pending } });
      } else if (action === "save") {
        result = await request(endpoint, { method: "POST", body: {
          id: profile.id || undefined, name: profile.name.trim(), model: profile.model.trim(),
          base_url: profile.base_url.trim(), api_key: key,
        } });
      } else if (action === "delete") {
        result = await request(path, { method: "DELETE" });
      } else {
        result = await request(path + "/" + action, { method: "POST" });
      }
      setItems(result.profiles);
      setAssignments(result.assignments ?? {});
      edit();
      setNotice({
        assign: "已保存各用途的模型选择。",
        save: !items?.length || profile.current ? "测试通过，已保存并启用。" : "测试通过，已保存。当前模型未变。",
        activate: "测试通过，已切换模型。",
        check: (profile.name || profile.model) + " 连接正常。",
        delete: "已删除模型配置。",
      }[action]);
    } catch (e) {
      const failure = e as { status?: number; code?: string };
      if (failure?.status === 401) { onUnauthorized(); return; }
      setError(errors[failure?.code ?? ""] ?? (failure?.status === 409 ? "当前操作冲突，请稍后重试。" :
        action === "delete" ? "删除失败，请刷新后重试。" : "测试失败，请检查地址、模型 ID、密钥和协议兼容性。"));
    } finally {
      setBusy("");
    }
    if (action !== "delete") {
      try { await onUpdated(); } catch { setError("无法刷新当前模型状态，请重新打开设置。"); }
    }
  }

  return <div className="gateway-profiles">
    <div className="resume-screening__settings-section-head">
      <div><h3 id="resume-screening-ai-settings-heading">AI 服务</h3><p>用于对话、邮件分析与写作、项目分析和简历筛选</p></div>
      {items && !draft && !pending && <button className={link} type="button" disabled={!!busy} onClick={() => edit(blank)}>新增模型</button>}
    </div>
    {!items && !error && <span role="status">正在读取配置…</span>}
    {!pending && items?.map(item => {
      const bound = purposes.filter(([purpose]) => assignments[purpose] === item.id);
      return <div key={item.id} className="gateway-profiles__item" data-current={item.current}>
        <strong>{item.name || item.model}</strong>
        {item.current && <b>当前 · {({ready:"已连接", unknown:"待测试", unavailable:"连接失败", unconfigured:"未配置"})[gateway.status]}</b>}
        <small>{item.name && item.model + " · "}{item.base_url}</small>
        {!!bound.length && <small>指定用于{bound.map(([, label]) => label).join("、")}</small>}
        {!draft && (deleting === item.id ? <div className="gateway-profiles__actions">
          确认删除此配置和密钥？
          <button type="button" disabled={!!busy} className={link} onClick={() => void run("delete", item)}>确认删除</button>
          <button type="button" disabled={!!busy} className={link} onClick={() => setDeleting("")}>取消</button>
        </div> : <div className="gateway-profiles__actions">
          {!item.current && <button type="button" disabled={!!busy} className={link} onClick={() => void run("activate", item)}>测试并切换</button>}
          <button type="button" disabled={!!busy} className={link} onClick={() => void run("check", item)}>测试连接</button>
          <button type="button" disabled={!!busy} className={link} onClick={() => edit(item)}>编辑</button>
          {!item.current && <button type="button" disabled={!!busy || !!bound.length} title={bound.length ? errors.model_gateway_profile_in_use : undefined} className={link} onClick={() => { edit(); setDeleting(item.id); }}>删除</button>}
        </div>)}
      </div>;
    })}
    {!!items?.length && !draft && !pending && <button className={link} type="button" disabled={!!busy}
      onClick={() => { edit(); setPending(assignments); }}>按用途选择模型</button>}
    {pending && <form className="resume-screening__form-stack gateway-profiles__assignments"
      onSubmit={event => { event.preventDefault(); void run("assign"); }}>
      <strong>按用途选择模型</strong>
      <small>未指定的用途跟随当前模型。指定后，切换当前模型不会改变该用途的选择。</small>
      {purposes.map(([purpose, label]) => <label key={purpose} className="resume-screening__history-label">
        {label}
        <select disabled={!!busy} value={pending[purpose] ?? ""} onChange={event => {
          const next = { ...pending };
          if (event.target.value) next[purpose] = event.target.value;
          else delete next[purpose];
          setPending(next);
        }}>
          <option value="">跟随当前模型 · {current?.name || current?.model}</option>
          {items?.map(item => <option key={item.id} value={item.id}>
            {item.name && item.name + " · "}{item.model} · {item.base_url}
          </option>)}
        </select>
      </label>)}
      <div className="gateway-profiles__actions">
        <button type="submit" className="resume-screening__button resume-screening__button--secondary"
          disabled={!!busy || purposes.every(([purpose]) => pending[purpose] === assignments[purpose])}>测试并保存</button>
        <button type="button" disabled={!!busy} className={link} onClick={() => edit()}>取消</button>
      </div>
    </form>}
    {draft && <form className="resume-screening__form-stack" onSubmit={e => { e.preventDefault(); void run("save", draft); }}>
      <strong>{draft.id ? "编辑模型" : "新增模型"}</strong>
      <small>仅支持兼容 OpenAI Chat Completions、可返回 JSON 的服务。填写基础地址，系统会追加 /chat/completions。密钥在{isHosted() ? "服务端" : "本机"}加密保存。</small>
      <label>配置名称（可选）<input disabled={!!busy} maxLength={100} value={draft.name} onChange={e => setDraft({...draft, name:e.target.value})}/></label>
      <label>基础地址<input type="url" disabled={!!busy} required maxLength={1000} placeholder="https://api.example.com/v1" value={draft.base_url}
        onChange={e => { setKey(""); setDraft({...draft, base_url:e.target.value}); }}/></label>
      <label>模型 ID<input disabled={!!busy} required maxLength={200} value={draft.model} onChange={e => setDraft({...draft, model:e.target.value})}/></label>
      <label>API 密钥<input type="password" autoComplete="new-password" disabled={!!busy} required={needsKey} maxLength={2000} value={key} placeholder={needsKey ? "输入此地址的密钥" : "留空沿用已保存的密钥"} onChange={e => setKey(e.target.value)}/></label>
      <div className="gateway-profiles__actions">
        <button type="submit" disabled={!!busy || !draft.model.trim() || !draft.base_url.trim() || (needsKey && !key.trim())} className="resume-screening__button resume-screening__button--secondary">
          {draft.current || !items?.length ? "测试并启用" : "测试并保存"}
        </button>
        {!!items?.length && <button type="button" disabled={!!busy} className={link} onClick={() => edit()}>取消</button>}
      </div>
    </form>}
    {(busy || notice) && <span role="status">{busy ? busy === "delete" ? "正在删除…" : "正在测试连接…" : notice}</span>}
    {error && <span role="alert">{error} {!items && <button type="button" className={link} onClick={() => setRetry(n => n+1)}>重试</button>}</span>}
  </div>;
}
