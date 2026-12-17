import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ResumeScreeningWorkspace } from "./resume-screening.js";
import { HostedGate, MessageDownload } from "./hosted-account.js";

const first = {
  display_name: "张三", user_id: "u", enabled: true, session_key: "first-key", tenant_id: "a",
  tenant_name: "组织甲", workspaces: [{id: "a", name: "组织甲"}, {id: "b", name: "组织乙"}],
};
const second = {...first, tenant_id: "b", tenant_name: "组织乙", session_key: "second-key"};
const inviteUrl = "https://example.test/?invite=opaque";
const meta = document.createElement("meta");
meta.name = "mailhub-hosted";
meta.content = "1";

const requests = vi.fn(async (path: string, init: RequestInit) => {
  switch (path) {
    case "/v1/account": return Response.json(first);
    case "/v1/auth/logout": return new Response(null, {status: 204});
    case "/v1/auth/switch": return Response.json(second);
    case "/v1/offline": return Response.json({enabled: init.method === "POST", available: true, expires_at: null});
    case "/api/workspace/chat": return Response.json({messages: []});
    case "/api/workspace/workbuddy/devices": return Response.json({devices: [], available:true, can_send:false});
    case "/api/workspace/gateway/profiles": return Response.json({profiles:[]});
    case "/api/workspace/connect/check": return Response.json({imap:{ok:true, visible:2, reported:2}, smtp:{ok:true}});
    case "/api/workspace/projects?code=&period=week": return Response.json({
      account:null, projects:[], selected:null, coverage:{}, report:null, unassigned:[],
    });
    case "/api/workspace/status": return Response.json({
      account: {connected: false, email_address: null}, gateway: {status: "unconfigured"}, folders: [],
    });
    case "/api/workspace/jobs":
    case "/api/workspace/outbox": return Response.json({items: []});
    default: throw new Error("Unexpected request " + path);
  }
});
const accountButton = () => screen.findByRole("button", {name:"平台账号"});
const fill = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), {target: {value}});
const key = (init: RequestInit) => new Headers(init.headers).get("X-MailHub-Session");
const unauthorized = () => Response.json({detail:"user_session_required"}, {status:401});
beforeEach(() => {
  document.head.append(meta);
  vi.stubGlobal("fetch", requests);
  vi.stubGlobal("BroadcastChannel", undefined);
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
    configurable: true, value(this: HTMLDialogElement) { this.open = true; },
  });
});
afterEach(() => {
  cleanup();
  meta.remove();
  window.history.replaceState(null, "", "/workspace");
  requests.mockReset();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Platform Core workspace", () => {
  it.each([false, true])("opens and completes an undated reminder in the same workspace (hosted: %s)", async hosted => {
    if (!hosted) meta.remove();
    const fallback = requests.getMockImplementation()!;
    requests.mockImplementation(async (path, init) => {
      if (path === "/api/workspace/status") return Response.json({
        account: {connected:true, email_address:"a@example.test"}, gateway:{status:"ready"}, folders:[],
      });
      if (path === "/api/workspace/assistant") return Response.json({
        version:1, scope:"user", tracking_scope:"tracking", items:[], references:[], projects:[],
        reminders:[{id:"r", task:"t", group:"g", project:"项目甲", text:"核对报价", due:"未标日期"}],
      });
      if (path === "/api/workspace/projects/discovery/task") return Response.json({});
      return fallback(path, init);
    });
    render(<ResumeScreeningWorkspace/>);
    fireEvent.click(await screen.findByRole("button",{name:"我的助理 1 条提醒"}));
    expect(screen.getByText("未排期 · 建议复核 · 待处理")).toBeTruthy();
    expect(screen.queryByRole("link",{name:"导入日历"})).toBeNull();
    fireEvent.click(screen.getByRole("button",{name:"完成"}));
    await screen.findByText("已标记完成");
    const completion = requests.mock.calls.find(([path])=>path.endsWith("/discovery/task"))![1];
    expect(JSON.parse(String(completion.body))).toEqual({scope:"tracking", id:"t", done:true, due:null});
    expect(key(completion)).toBe(hosted ? first.session_key : null);
    expect(requests.mock.calls.some(([path])=>path==="/v1/account")).toBe(hosted);
  });

  it("requires platform credentials and a challenged TOTP before mounting the complete workspace", async () => {
    window.history.replaceState(null, "", "/workspace#token=local-only");
    requests.mockResolvedValueOnce(unauthorized())
      .mockResolvedValueOnce(Response.json({detail:"totp_required"},{status:428}))
      .mockResolvedValueOnce(Response.json(first));
    render(<ResumeScreeningWorkspace/>);
    await screen.findByLabelText("平台账号");
    expect(window.location.hash).toBe("");
    fill("平台账号", " user ");
    fill("平台密码", "secret-123");
    fireEvent.click(screen.getByRole("button",{name:"登录"}));
    await screen.findByLabelText("动态验证码");
    fill("动态验证码", "123456");
    fireEvent.click(screen.getByRole("button",{name:"验证并登录"}));
    await accountButton();
    expect(screen.getByRole("button",{name:"设置"})).toBeTruthy();
    expect(requests.mock.calls.map(([path])=>path)).toEqual([
      "/v1/account", "/v1/auth/login", "/v1/auth/login", "/api/workspace/status", "/api/workspace/jobs",
      "/api/workspace/chat", "/api/workspace/outbox", "/api/workspace/projects?code=&period=week",
    ]);
    expect(JSON.parse(String(requests.mock.calls[2][1].body))).toEqual({
      identifier:"user",password:"secret-123",totp_code:"123456",
    });
    for (const [path, init] of requests.mock.calls) {
      expect(init).toMatchObject({credentials:"same-origin", mode:"same-origin", cache:"no-store", redirect:"error"});
      expect(new Headers(init.headers).get("X-MailHub-Client")).toBe("workspace");
      expect(key(init)).toBe(path.startsWith("/api/workspace/") ? first.session_key : null);
    }
  });

  it("inspects invitations before accepting and blocks unauthorized organizations", async () => {
    requests.mockResolvedValueOnce(unauthorized())
      .mockResolvedValueOnce(Response.json({account:"a***@example.test",organization:"组织甲"}))
      .mockResolvedValueOnce(Response.json({...first, enabled:false}));
    render(<ResumeScreeningWorkspace/>);
    fireEvent.click(await screen.findByRole("button",{name:"凭邀请加入组织"}));
    expect(screen.queryByLabelText("平台密码")).toBeNull();
    fill("邀请链接或邀请码", inviteUrl);
    fireEvent.click(screen.getByRole("button",{name:"核对邀请"}));
    await screen.findByText("组织甲 · a***@example.test");
    fill("平台密码", "new-secret");
    fireEvent.click(screen.getByRole("button",{name:"确认加入并登录"}));
    await screen.findByText("当前组织尚未授权使用 MailHub");
    expect(requests.mock.calls.map(([path]) => path)).toEqual(["/v1/account","/v1/auth/invite/inspect","/v1/auth/invite"]);
    expect(JSON.parse(String(requests.mock.calls[1][1].body))).toEqual({invitation: inviteUrl});
    expect(JSON.parse(String(requests.mock.calls[2][1].body))).toEqual({invitation: inviteUrl, password:"new-secret"});
    expect(screen.queryByRole("button",{name:"设置"})).toBeNull();
  });

  it("retains the mailbox check flow without using the platform password or storing the mailbox secret", async () => {
    render(<ResumeScreeningWorkspace/>);
    fireEvent.click(await screen.findByRole("button",{name:"设置"}));
    fill("邮箱地址","a@example.test");
    fill("IMAP 客户端授权码","mailbox-code");
    fireEvent.click(screen.getByRole("button",{name:"仅验证连接"}));
    await screen.findByText(/SMTP 登录成功/);
    await screen.findByText(/尚未连接设备/);
    const check = requests.mock.calls.find(([path])=>path==="/api/workspace/connect/check")![1];
    expect(key(check)).toBe(first.session_key);
    expect(JSON.parse(String(check.body))).toEqual({email_address:"a@example.test",authorization_code:"mailbox-code"});
    expect((screen.getByLabelText("IMAP 客户端授权码") as HTMLInputElement).value).toBe("");
    expect(JSON.stringify(window.localStorage)).not.toContain("mailbox-code");
  });

  it("prevents enabling unavailable background processing while preserving the logout action", async () => {
    render(<ResumeScreeningWorkspace/>);
    const button = await accountButton();
    requests.mockResolvedValueOnce(Response.json({enabled:false,available:false,expires_at:null}));
    fireEvent.click(button);
    const control = await screen.findByRole("switch",{name:"长期授权",checked:false});
    expect(control.hasAttribute("disabled")).toBe(true);
    expect(screen.getByRole("button",{name:"退出登录"}).hasAttribute("disabled")).toBe(false);
  });

  it("uses the previous key to switch, cancels old requests, and logs out with the new key", async () => {
    render(<ResumeScreeningWorkspace/>);
    fireEvent.click(await accountButton());
    fireEvent.click(await screen.findByRole("switch",{name:"长期授权",checked:false}));
    await screen.findByRole("switch",{name:"长期授权",checked:true});
    const offline = requests.mock.calls.filter(([path])=>path==="/v1/offline");
    expect(offline.map(([,init])=>key(init))).toEqual([first.session_key,first.session_key]);
    expect(JSON.parse(String(offline[1][1].body))).toEqual({enabled:true,persistent:true});
    fill("当前组织","b");
    await waitFor(() => expect(screen.getByRole("button",{name:"平台账号"}).title).toContain("组织乙"));
    expect(requests.mock.calls[1][1].signal?.aborted).toBe(true);
    const change = requests.mock.calls.find(([path])=>path==="/v1/auth/switch")![1];
    expect(key(change)).toBe(first.session_key);
    expect(JSON.parse(String(change.body))).toEqual({tenant_id:"b"});
    expect(key(requests.mock.calls.at(-1)![1])).toBe(second.session_key);
    fireEvent.click(await accountButton());
    fireEvent.click(await screen.findByRole("button",{name:"退出登录"}));
    await screen.findByLabelText("平台密码");
    expect(key(requests.mock.calls.at(-1)![1])).toBe(second.session_key);
    expect(screen.queryByText("张三")).toBeNull();
  });

  it.each([401,409])("clears an old tab on session error %i without displaying stale data", async status => {
    render(<ResumeScreeningWorkspace/>);
    const button = await accountButton();
    requests.mockResolvedValueOnce(Response.json({detail:"session_changed"}, {status}));
    fireEvent.click(button);
    await screen.findByText("登录状态已变化，请重新检查当前账号。");
    expect(screen.queryByRole("button",{name:"设置"})).toBeNull();
  });

  it("keeps organization switch and logout available if mailbox permission is revoked after login", async () => {
    requests.mockResolvedValueOnce(Response.json(first))
      .mockResolvedValueOnce(Response.json({detail:"mail_connect_required"}, {status:403}));
    render(<ResumeScreeningWorkspace/>);
    await screen.findByText("当前组织尚未授权使用 MailHub");
    expect(screen.getByLabelText("当前组织")).toBeTruthy();
    expect(screen.getByRole("button",{name:"退出登录"})).toBeTruthy();
    expect(screen.queryByRole("button",{name:"设置"})).toBeNull();
  });

  it("removes the workspace when another tab signs out", async () => {
    let notify: () => void;
    vi.stubGlobal("BroadcastChannel", class {
      set onmessage(callback: () => void) { notify = callback; }
      close() {}
    });
    render(<ResumeScreeningWorkspace/>);
    await accountButton();
    act(() => notify());
    expect(screen.queryByRole("button",{name:"设置"})).toBeNull();
  });

  it("downloads original mail through the authenticated client", async () => {
    const href = "/api/workspace/mailbox/messages/m/raw";
    requests.mockResolvedValueOnce(Response.json(first)).mockResolvedValueOnce(new Response("mail"));
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL() { return "blob:test"; }
      static revokeObjectURL() {}
    });
    render(<HostedGate><MessageDownload href={href} download="mailhub-message.eml">下载</MessageDownload></HostedGate>);
    fireEvent.click(await screen.findByRole("button",{name:"下载"}));
    await waitFor(() => expect(click).toHaveBeenCalledOnce());
    expect(requests.mock.calls[1][0]).toBe(href);
    expect(key(requests.mock.calls[1][1])).toBe(first.session_key);
    expect(click.mock.contexts[0]).toMatchObject({download:"mailhub-message.eml",href:"blob:test"});
  });
});
