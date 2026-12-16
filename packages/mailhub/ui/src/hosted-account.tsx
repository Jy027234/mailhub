import { createContext, useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import "./hosted-account.css";

type Profile = {
  session_key: string;
  user_id: string;
  display_name: string;
  tenant_id: string;
  tenant_name: string;
  enabled: boolean;
  workspaces: { id: string; name: string }[];
};

export interface HostedSession {
  profile: Profile;
  signal: AbortSignal;
  expire: () => void;
  deny: () => void;
  change: (tenant?: string) => void;
}

const Account = createContext<HostedSession | null>(null);
export const useHostedSession = () => useContext(Account);
export const isHosted = () => typeof document !== "undefined" && !!document.querySelector('meta[name="mailhub-hosted"][content="1"]');

const primary = "resume-screening__button resume-screening__button--primary";
const secondary = "resume-screening__button resume-screening__button--secondary";
const link = "resume-screening__link-button";
const changed = "登录状态已变化，请重新检查当前账号。";

// Keep the key bound to the original component tree, including requests started by late callbacks.
export async function hostedFetch(path: string, options: RequestInit, session?: HostedSession) {
  const headers = new Headers(options.headers);
  headers.set("X-MailHub-Client", "workspace");
  if (session) headers.set("X-MailHub-Session", session.profile.session_key);
  const response = await fetch(path, {
    ...options, headers, mode: "same-origin", credentials: "same-origin", redirect: "error", cache: "no-store",
    signal: options.signal ?? session?.signal,
  });
  if (session && response.status === 401) session.expire();
  if (session && (response.status === 409 || response.status === 403)) {
    const data = await response.clone().json().catch(() => null);
    const code = data?.detail ?? data?.code;
    if (code === "session_changed" || code === "membership_required") session.expire();
    else if (code === "mailhub_not_enabled" || code === "mail_connect_required") session.deny();
  }
  return response;
}

class AccountError extends Error {
  constructor(readonly status: number, code: unknown) {
    super(code === "invalid_invitation" ? "请粘贴完整的邀请链接或邀请码。"
      : code === "invitation_unavailable" ? "邀请已失效或不适用于此组织，请联系管理员。"
      : code === "offline_unavailable" ? "长期授权暂不可用，请联系组织管理员。"
      : code === "session_changed" ? changed
      : status === 403 ? "没有访问权限，请联系组织管理员。"
      : status === 422 ? "请检查填写的信息后重试。"
      : status === 429 ? "操作过于频繁，请稍后再试。"
      : "平台服务暂不可用，请稍后重试。");
  }
}
const reason = (error: unknown) => error instanceof AccountError ? error.message : "请求未完成，请检查网络后重试。";

async function api<T>(path: string, signal: AbortSignal, body?: unknown, session?: HostedSession): Promise<T> {
  const response = await hostedFetch("/v1/" + path, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(30000)]),
    method: body ? "POST" : "GET",
    headers: { Accept: "application/json", ...(body ? {"Content-Type":"application/json"} : {}) },
    body: JSON.stringify(body),
  }, session);
  if (response.status === 204) return undefined as T;
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) throw new AccountError(response.status, data?.detail);
  return data;
}

function Entry({children}: {children: ReactNode}) {
  return <main className="resume-screening resume-screening--state mh-entry">
    <section className="resume-screening__state-card">
      <div className="resume-screening__brand">
        <span className="resume-screening__brand-mark" aria-hidden="true"><i/><i/><i/><i/></span>
        MailHub
      </div>
      {children}
    </section>
  </main>;
}

type Invitation = {organization: string; account: string};
function SignIn({signal, onLogin}: {signal: AbortSignal; onLogin: (profile: Profile) => void}) {
  const [invite, setInvite] = useState(false);
  const [target, setTarget] = useState<Invitation | null>(null);
  const [verify, setVerify] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const inspect = invite && !target;
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = new FormData(event.currentTarget);
    const invitation = String(form.get("invitation") ?? "").trim();
    const display_name = String(form.get("display_name") ?? "").trim();
    setBusy(true);
    setError("");
    try {
      if (inspect) {
        setTarget(await api<Invitation>("auth/invite/inspect", signal, {invitation}));
        return;
      }
      const profile = await api<Profile>(invite ? "auth/invite" : "auth/login", signal, {
        ...(invite ? { invitation, display_name: display_name || undefined } : {identifier: String(form.get("identifier")).trim()}),
        password: form.get("password"),
        totp_code: verify ? form.get("totp_code") : undefined,
      });
      if (!signal.aborted) onLogin(profile);
    } catch (failure) {
      if (failure instanceof AccountError && failure.status === 428) setVerify(true);
      else setError(failure instanceof AccountError && failure.status === 401
        ? (verify ? "请检查平台密码和动态验证码。" : "登录失败，请检查账号和密码。") : reason(failure));
    } finally {
      setBusy(false);
    }
  }
  return <Entry>
    <h1>{invite ? "凭邀请加入组织" : "登录邮件工作台"}</h1>
    <p>{inspect ? "先核对邀请中的组织和账号。" : target ? "新用户请设置至少 8 位密码，已有平台账号请使用原密码。" : "使用 Platform Core 账号登录"}</p>
    <form method="post" key={String(invite)} onSubmit={submit}>
      <fieldset className="resume-screening__form-stack" disabled={busy}>
        {invite ? <label>邀请链接或邀请码
          <input name="invitation" required maxLength={2048} autoComplete="off" spellCheck={false}
            onChange={() => {setTarget(null); setVerify(false); setError("");}}/>
        </label> : <label>平台账号<input name="identifier" required maxLength={320} autoComplete="username" spellCheck={false}/></label>}
        {target && <>
          <div className="mh-invitation" role="status">{target.organization} · {target.account}</div>
          <label>显示名称（选填）<input name="display_name" maxLength={120} autoComplete="name"/></label>
        </>}
        {!inspect && <label>平台密码<input name="password" type="password" required minLength={invite ? 8 : 1}
          maxLength={1024} autoComplete={invite ? "new-password" : "current-password"}/></label>}
        {verify && <label>动态验证码<input name="totp_code" autoFocus required inputMode="numeric" pattern="[0-9]{6}"
          maxLength={6} placeholder="6 位数字" autoComplete="one-time-code"/></label>}
        {error && <div className="mh-login-error" role="alert">{error}</div>}
        <button type="submit" className={primary}>{busy ? "正在提交…" : inspect ? "核对邀请" : verify ? "验证并登录" : invite ? "确认加入并登录" : "登录"}</button>
        <button type="button" className={link} onClick={() => {
          setInvite(!invite); setTarget(null); setVerify(false); setError("");
        }}>{invite ? "返回登录" : "凭邀请加入组织"}</button>
      </fieldset>
    </form>
  </Entry>;
}

type State = {loading: string} | {login: true} | {error: string} | {session: HostedSession};

export function HostedGate({children}: {children: ReactNode}) {
  const [state, setState] = useState<State>({loading: "正在检查登录状态…"});
  const active = useRef<AbortController | null>(null);
  const channel = useRef<BroadcastChannel | null>(null);

  function reset(next: State) {
    active.current?.abort();
    active.current = new AbortController();
    setState(next);
    return active.current.signal;
  }

  function clearLocation() {
    window.history.replaceState(null, "", window.location.pathname);
  }

  function lock() {
    reset({error: changed});
    clearLocation();
  }

  function enter(profile: Profile, signal: AbortSignal) {
    if (!profile.session_key || !Array.isArray(profile.workspaces)) throw new AccountError(503, null);
    const session: HostedSession = {
      profile, signal,
      expire: () => { if (!signal.aborted) lock(); },
      deny: () => {
        if (signal.aborted) return;
        const next = reset({loading: "正在检查权限…"});
        clearLocation();
        enter({...profile, enabled: false}, next);
      },
      change: tenant => { if (!signal.aborted) void change(session, tenant); },
    };
    setState({session});
  }

  async function restore() {
    const signal = reset({loading: "正在检查登录状态…"});
    try {
      const profile = await api<Profile>("account", signal);
      if (!signal.aborted) enter(profile, signal);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof AccountError && (error.status === 401 || error.status === 403)) {
        clearLocation();
        setState({login: true});
      } else setState({error: reason(error)});
    }
  }

  async function change(previous: HostedSession, tenant?: string) {
    clearLocation();
    const signal = reset({loading: tenant ? "正在切换组织…" : "正在退出…"});
    try {
      const profile = await api<Profile>(tenant ? "auth/switch" : "auth/logout", signal,
        tenant ? {tenant_id: tenant} : {}, previous);
      if (signal.aborted) return;
      channel.current?.postMessage(tenant ? "changed" : "logout");
      if (tenant) enter(profile, signal);
      else setState({login: true});
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof AccountError && error.status === 401) setState({login: true});
      else setState({error: (tenant ? "切换组织未完成。" : "未能确认退出。") + reason(error)});
    }
  }

  useEffect(() => {
    if (window.location.hash) window.history.replaceState(null, "", window.location.pathname + window.location.search);
    if (window.BroadcastChannel) {
      channel.current = new BroadcastChannel("mailhub-account");
      channel.current.onmessage = lock;
    }
    void restore();
    const hide = () => reset({error: changed});
    window.addEventListener("pagehide", hide);
    return () => {
      active.current?.abort();
      channel.current?.close();
      window.removeEventListener("pagehide", hide);
    };
  }, []);

  const session = "session" in state ? state.session : null;
  useEffect(() => {
    if (!session) return;
    const check = async () => {
      if (document.hidden) return;
      try {
        const profile = await api<Profile>("account", session.signal);
        if (profile.session_key !== session.profile.session_key) session.expire();
        else if (!profile.enabled && session.profile.enabled) session.deny();
      } catch (error) {
        if (error instanceof AccountError && [401, 403].includes(error.status)) session.expire();
      }
    };
    window.addEventListener("focus", check);
    document.addEventListener("visibilitychange", check);
    const timer = window.setInterval(check, 60000);
    return () => {
      window.removeEventListener("focus", check);
      document.removeEventListener("visibilitychange", check);
      window.clearInterval(timer);
    };
  }, [session]);

  if ("loading" in state) return <Entry><h1 role="status">{state.loading}</h1></Entry>;
  if ("error" in state) return <Entry><h1>检查登录状态</h1><p role="alert">{state.error}</p>
    <button className={secondary} onClick={restore}>重新检查登录状态</button></Entry>;
  if ("login" in state) return <SignIn signal={active.current!.signal} onLogin={profile => {
    channel.current?.postMessage("changed");
    enter(profile, active.current!.signal);
  }}/>;
  return <Account.Provider value={state.session} key={state.session.profile.session_key}>
    {state.session.profile.enabled ? children : <Entry>
      <h1>当前组织尚未授权使用 MailHub</h1>
      <p>请联系组织管理员开通权限，或切换到其他组织。</p>
      <ProfilePanel session={state.session}/>
      <button className={link} onClick={restore}>重新检查权限</button>
    </Entry>}
  </Account.Provider>;
}

function ProfilePanel({session}: {session: HostedSession}) {
  const {profile, change} = session;
  const others = profile.workspaces.filter(w => w.id !== profile.tenant_id);
  return <div className="mh-profile">
    <strong>{profile.display_name || profile.user_id}</strong>
    <label>当前组织
      <select disabled={!others.length} value={profile.tenant_id} onChange={event => change(event.target.value)}>
        <option value={profile.tenant_id}>{profile.tenant_name}</option>
        {others.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
      </select>
    </label>
    {profile.enabled && <PersistentAccess session={session}/>}
    <button className={secondary} onClick={() => change()}>退出登录</button>
  </div>;
}

function PersistentAccess({session}: {session: HostedSession}) {
  const [enabled, setEnabled] = useState<boolean>();
  const [available, setAvailable] = useState(true);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  async function update(next?: boolean) {
    setBusy(true);
    setError("");
    try {
      const result = await api<{enabled: boolean; available: boolean}>("offline", session.signal,
        next === undefined ? undefined : {enabled: next, persistent: true}, session);
      if (typeof result.enabled !== "boolean") throw new AccountError(503, null);
      setEnabled(result.enabled);
      setAvailable(result.available);
    } catch (failure) {
      setEnabled(undefined);
      setError("无法确认长期授权状态。" + reason(failure));
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => { void update(); }, [session]);
  return <section className="mh-persistent">
    <div><strong>长期授权</strong>
      {enabled !== undefined && <button type="button" role="switch" aria-checked={enabled} aria-label="长期授权"
        disabled={busy || (!available && !enabled)} onClick={() => update(!enabled)}>{enabled ? "已开启" : "已关闭"}</button>}
    </div>
    <p>开启后，退出登录或会话过期时，邮箱同步、自动跟踪等已启用的后台任务仍会继续，直到你关闭授权或组织撤销权限。</p>
    {!available && <p role="status">当前组织的后台服务暂不可用，请联系管理员。</p>}
    {busy && <span role="status">正在检查授权状态…</span>}
    {error && <span role="alert">{error} <button className={link} onClick={() => update()}>重新检查</button></span>}
  </section>;
}

export function AccountButton({disabled}: {disabled: boolean}) {
  const session = useHostedSession();
  const dialog = useRef<HTMLDialogElement>(null);
  const [opened, setOpened] = useState(false);
  if (!session) return null;
  const name = session.profile.display_name || session.profile.user_id;
  return <>
    <button type="button" className="mh-avatar" aria-label="平台账号" title={name + " · " + session.profile.tenant_name}
      aria-haspopup="dialog" disabled={disabled} onClick={() => { setOpened(true); dialog.current?.showModal(); }}>
      {Array.from(name.trim())[0]?.toUpperCase()}
    </button>
    <dialog className="mh-account-dialog" ref={dialog} aria-labelledby="mh-account-title" onClose={() => setOpened(false)}>
      <div className="resume-screening__settings-heading">
        <h2 id="mh-account-title">平台账号</h2>
        <button className="resume-screening__icon-button" aria-label="关闭账号设置" onClick={() => dialog.current?.close()}>×</button>
      </div>
      {opened && <ProfilePanel session={session}/>}
    </dialog>
  </>;
}

export function MessageDownload({href, download, className, children}: {
  href: string; download: string; className?: string; children: ReactNode;
}) {
  const session = useHostedSession();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  if (!session) return <a className={className} href={href} download={download}>{children}</a>;
  async function save() {
    if (!session || busy) return;
    setBusy(true);
    setFailed(false);
    try {
      const response = await hostedFetch(href, {headers: {Accept: "message/rfc822"}}, session);
      if (!response.ok) throw new Error();
      const blob = await response.blob();
      if (session.signal.aborted) return;
      const anchor = document.createElement("a");
      anchor.download = download;
      anchor.href = URL.createObjectURL(blob);
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(anchor.href), 1000);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }
  return <>
    <button type="button" className={className ?? link} disabled={busy} onClick={save}>{busy ? "正在下载…" : children}</button>
    {failed && <span role="alert">下载失败，请重试。</span>}
  </>;
}
