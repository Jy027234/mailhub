import { useEffect, useState } from "react";
import { hostedFetch, useHostedSession, type HostedSession } from "./hosted-account.js";
import "./workbuddy-settings.css";

const path = "/api/workspace/workbuddy/devices";
const link = "resume-screening__link-button";
const permissions = {
  "mail.read": "读取邮件",
  "projects.read": "查看项目",
  "drafts.create": "创建草稿",
  "send.request": "提交发信请求",
};
type Device = {
  id: string; name: string; scopes: string[]; revision: number;
  created_at: number; last_used_at: number | null; expires_at: number; renew_until: number;
};
type Devices = {devices: Device[]; available: boolean; can_send: boolean};
type Change = {action: "renew" | "revoke"} | {action: "update"; scopes: string[]};
const date = (seconds: number) => new Date(seconds * 1000).toLocaleString("zh-CN", {dateStyle:"short", timeStyle:"short"});

export function WorkBuddySettings() {
  const session = useHostedSession();
  return session ? <DeviceList key={session.profile.session_key} session={session}/> : null;
}

function DeviceList({session}: {session: HostedSession}) {
  const [data, setData] = useState<Devices>();
  const [busy, setBusy] = useState(true);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  async function sync(change?: {device: Device; body: Change}) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const response = change
        ? await hostedFetch(path + "/" + encodeURIComponent(change.device.id), {
            method: "POST", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({...change.body, revision: change.device.revision}),
          }, session)
        : await hostedFetch(path, {}, session);
      if (!response.ok) {
        setData(undefined);
        setError(response.status === 409 ? "授权状态已变化，请刷新后重新核对。" :
          response.status === 403 ? "当前账号无权执行此操作，请刷新权限。" : "无法确认授权状态，请刷新后核对。");
        return;
      }
      const result: Devices = await response.json();
      if (!Array.isArray(result.devices)) throw new Error();
      setData(result);
      if (change) {
        const message = {update:"权限已保存", renew:"授权已续期", revoke:"授权已撤销"}[change.body.action];
        setNotice(change.device.name + " · " + message);
      }
    } catch {
      setData(undefined);
      setError("无法确认授权状态，请检查网络并刷新。");
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => { void sync(); }, [session]);

  return <section className="resume-screening__settings-section mh-workbuddy" aria-labelledby="mh-workbuddy-title">
    <div className="resume-screening__settings-section-head">
      <div><h3 id="mh-workbuddy-title">WorkBuddy 设备</h3>
        <p>首次连接时，在 WorkBuddy 调用 mailhub_connect，在电脑弹窗中登录并授权。之后可自动连接。</p>
      </div>
      <button type="button" className={link} disabled={busy} onClick={() => sync()}>刷新设备</button>
    </div>
    {busy && <p role="status">正在同步设备授权…</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {data && <>
      {!data.available ? <p>当前组织暂不可连接 WorkBuddy，请联系管理员。</p> :
        !data.devices.length && <p>尚未连接设备。授权后请刷新设备列表。</p>}
      {!!data.devices.length && <p>每次使用可自动续期至 30 天，最长 90 天。手动续期将重新计算期限，过期后需重新登录。</p>}
      {data.devices.map(device => <DeviceRow key={device.id + ":" + device.revision} device={device}
        busy={busy} available={data.available} canSend={data.can_send}
        save={body => sync({device, body})}/>)}
    </>}
  </section>;
}

function DeviceRow({device, busy, available, canSend, save}: {
  device: Device; busy: boolean; available: boolean; canSend: boolean; save: (body: Change) => void;
}) {
  const [mode, setMode] = useState<"edit" | "revoke" | null>(null);
  const [scopes, setScopes] = useState(device.scopes);
  const expired = Math.min(device.expires_at, device.renew_until) * 1000 <= Date.now();
  const changed = scopes.length !== device.scopes.length || scopes.some(id => !device.scopes.includes(id));
  const toggle = (id: string, checked: boolean) => {
    setScopes(checked ? [...scopes, id] : scopes.filter(scope =>
      scope !== id && !(id === "drafts.create" && scope === "send.request")));
  };
  function submit(body: Change) {
    setMode(null);
    save(body);
  }
  return <article aria-label={device.name}>
    <strong>{device.name}</strong>
    <p>授权于 {date(device.created_at)} · {device.last_used_at ? "上次使用 " + date(device.last_used_at) : "尚未使用"}</p>
    <p>{expired ? "已过期，请重新登录" : "到期 " + date(device.expires_at) + " · 最长至 " + date(device.renew_until)}</p>
    {mode === "edit" ? <>
      <div className="mh-workbuddy__actions">
        {Object.entries(permissions).map(([id, label]) =>
          <label key={id}><input type="checkbox" checked={scopes.includes(id)}
            disabled={busy || (id === "send.request" && (!scopes.includes("drafts.create") || (!canSend && !device.scopes.includes(id))))}
            onChange={event => toggle(id, event.target.checked)}/>{label}</label>)}
      </div>
      <p>提交发信请求需允许创建草稿，邮件仍须你确认后才会发出。{!canSend && "当前账号不可新增发信请求权限。"}</p>
      {!scopes.length && <p>如需移除所有权限，请取消编辑并撤销授权。</p>}
    </> : <p>{device.scopes.map(id => permissions[id as keyof typeof permissions] ?? id).join("、")}</p>}
    {mode === "revoke" && <p>撤销后，此设备需重新登录并授权才能连接。</p>}
    <div className="mh-workbuddy__actions">
      {!mode ? <>
        <button type="button" className={link} disabled={busy || expired || !available}
          onClick={() => { setScopes(device.scopes); setMode("edit"); }}>管理权限</button>
        <button type="button" className={link} disabled={busy || expired || !available}
          onClick={() => submit({action:"renew"})}>手动续期</button>
        <button type="button" className={link} disabled={busy} onClick={() => setMode("revoke")}>撤销授权</button>
      </> : <>
        {mode === "edit"
          ? <button type="button" className={link} disabled={busy || !changed || !scopes.length || expired || !available}
              onClick={() => submit({action:"update", scopes})}>保存权限</button>
          : <button type="button" className={link} disabled={busy} onClick={() => submit({action:"revoke"})}>确认撤销</button>}
        <button type="button" className={link} disabled={busy} onClick={() => setMode(null)}>取消</button>
      </>}
    </div>
  </article>;
}
