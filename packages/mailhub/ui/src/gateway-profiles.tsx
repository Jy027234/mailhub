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
  model_gateway_url_invalid: "请输入 HTTPS 基础地址，本机可用 HTTP。地址中不能包含账号、密码或查询参数。",
  model_gateway_auth_failed: "认证失败，请检查密钥和模型权限。",
  model_gateway_model_invalid: "请检查模型 ID 和访问权限。",
  model_gateway_endpoint_not_found: "找不到接口，请核对基础地址和模型 ID。",
  model_gateway_rate_limited: "服务请求过多，请稍后再试。",
  model_gateway_unreachable: "无法连接，请检查网络和基础地址。",
  model_gateway_profiles_changed: "配置已变化，请重新打开设置。",
  model_gateway_profile_missing: "配置已删除，请重新打开设置。",
};

export function GatewayProfiles({ request, gateway, onUpdated, onUnauthorized }: Props) {
  const [items, setItems] = useState<Profile[]>();
  const [draft, setDraft] = useState<Profile>();
  const [key, setKey] = useState("");
  const [deleting, setDeleting] = useState("");
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const original = items?.find(item => item.id === draft?.id);
  const needsKey = !original || original.base_url !== draft?.base_url.trim();

  useEffect(() => {
    let live = true;
    setError("");
    request<{ profiles: Profile[] }>(endpoint).then(({ profiles }) => {
      if (!live) return;
      setItems(profiles);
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
    setKey("");
    setDeleting("");
    setError("");
    setNotice("");
  }

  async function run(action: "save" | "activate" | "check" | "delete", profile: Profile) {
    setBusy(action);
    setError("");
    setNotice("");
    setKey("");
    const path = endpoint + "/" + encodeURIComponent(profile.id);
    try {
      const options = action === "save" ? {
        method: "POST", body: {
          id: profile.id || undefined, name: profile.name.trim(), model: profile.model.trim(),
          base_url: profile.base_url.trim(), api_key: key,
        },
      } : { method: action === "delete" ? "DELETE" : "POST" };
      const result = await request<{ profiles: Profile[] }>(
        action === "save" ? endpoint : action === "delete" ? path : path + "/" + action, options,
      );
      setItems(result.profiles);
      edit();
      setNotice({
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
      <div><h3 id="resume-screening-ai-settings-heading">AI 服务</h3><p>用于项目分析、对话和简历筛选</p></div>
      {items && !draft && <button className={link} type="button" disabled={!!busy} onClick={() => edit(blank)}>新增模型</button>}
    </div>
    {!items && !error && <span role="status">正在读取配置…</span>}
    {items?.map(item => <div key={item.id} className="gateway-profiles__item" data-current={item.current}>
      <strong>{item.name || item.model}</strong>
      {item.current && <b>当前 · {({ready:"已连接", unknown:"待测试", unavailable:"连接失败", unconfigured:"未配置"})[gateway.status]}</b>}
      <small>{item.name && item.model + " · "}{item.base_url}</small>
      {!draft && (deleting === item.id ? <div className="gateway-profiles__actions">
        确认删除此配置和密钥？
        <button type="button" disabled={!!busy} className={link} onClick={() => void run("delete", item)}>确认删除</button>
        <button type="button" disabled={!!busy} className={link} onClick={() => setDeleting("")}>取消</button>
      </div> : <div className="gateway-profiles__actions">
        {!item.current && <button type="button" disabled={!!busy} className={link} onClick={() => void run("activate", item)}>测试并切换</button>}
        <button type="button" disabled={!!busy} className={link} onClick={() => void run("check", item)}>测试连接</button>
        <button type="button" disabled={!!busy} className={link} onClick={() => edit(item)}>编辑</button>
        {!item.current && <button type="button" disabled={!!busy} className={link} onClick={() => { edit(); setDeleting(item.id); }}>删除</button>}
      </div>)}
    </div>)}
    {draft && <form className="resume-screening__form-stack" onSubmit={e => { e.preventDefault(); void run("save", draft); }}>
      <strong>{draft.id ? "编辑模型" : "新增模型"}</strong>
      <small>仅支持兼容 OpenAI Chat Completions、可返回 JSON 的服务。填写基础地址，系统会追加 /chat/completions。密钥在本机加密保存。</small>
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
