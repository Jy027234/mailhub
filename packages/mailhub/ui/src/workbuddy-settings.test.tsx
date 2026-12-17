import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { HostedGate } from "./hosted-account.js";
import { WorkBuddySettings } from "./workbuddy-settings.js";

const path = "/api/workspace/workbuddy/devices";
const device = {
  id:"laptop", name:"办公电脑", scopes:["mail.read"], revision:1,
  created_at:1700000000, last_used_at:null, expires_at:4000000000, renew_until:4100000000,
};
const list = {available:true, can_send:true, devices:[device]};
const click = (name:string) => fireEvent.click(screen.getByRole("button", {name}));
const checkbox = (name:string) => screen.getByRole("checkbox", {name}) as HTMLInputElement;
async function open(data = list) {
  const request = vi.fn<(path:string, init:RequestInit) => Promise<Response>>()
    .mockResolvedValueOnce(Response.json({session_key:"test", enabled:true, workspaces:[]}))
    .mockResolvedValueOnce(Response.json(data));
  vi.stubGlobal("fetch", request);
  vi.stubGlobal("BroadcastChannel", undefined);
  render(<HostedGate><WorkBuddySettings/></HostedGate>);
  await screen.findByText(device.name);
  return request;
}
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("does not expose device settings without a hosted session", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const {container} = render(<WorkBuddySettings/>);
  expect(container.childElementCount).toBe(0);
  expect(fetch).not.toHaveBeenCalled();
});

it("requires draft access for send requests and uses returned revisions to renew and revoke", async () => {
  const request = await open();
  click("管理权限");
  expect(checkbox("提交发信请求").disabled).toBe(true);
  fireEvent.click(checkbox("读取邮件"));
  expect((screen.getByText("保存权限") as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(checkbox("创建草稿"));
  fireEvent.click(checkbox("提交发信请求"));
  fireEvent.click(checkbox("创建草稿"));
  expect(checkbox("提交发信请求").checked).toBe(false);
  fireEvent.click(checkbox("创建草稿"));
  fireEvent.click(checkbox("提交发信请求"));
  const scopes = ["drafts.create","send.request"];
  request.mockResolvedValueOnce(Response.json({...list,devices:[{...device, scopes,revision:2}]}));
  click("保存权限");
  await screen.findByText(/权限已保存/);
  request.mockResolvedValueOnce(Response.json({...list,devices:[{...device, scopes,revision:3}]}));
  click("手动续期");
  await screen.findByText(/授权已续期/);
  click("撤销授权");
  click("取消");
  expect(request).toHaveBeenCalledTimes(4);
  click("撤销授权");
  request.mockResolvedValueOnce(Response.json({...list,devices:[]}));
  click("确认撤销");
  await screen.findByText(/尚未连接设备/);
  expect(request.mock.calls.slice(2).map(([url, init]) => {
    expect(url).toBe(path + "/laptop");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("X-MailHub-Session")).toBe("test");
    return JSON.parse(String(init.body));
  })).toEqual([{action:"update",revision:1,scopes},{action:"renew",revision:2},{action:"revoke",revision:3}]);
});

it("blocks new send access when unavailable and clears stale actions on conflict or session change", async () => {
  const request = await open({...list,can_send:false});
  click("管理权限");
  fireEvent.click(checkbox("创建草稿"));
  expect(checkbox("提交发信请求").disabled).toBe(true);
  request.mockResolvedValueOnce(Response.json({detail:"revision_conflict"},{status:409}));
  click("保存权限");
  await screen.findByText(/授权状态已变化/);
  expect(screen.queryByText(device.name)).toBeNull();
  request.mockResolvedValueOnce(Response.json({detail:"session_changed"},{status:409}));
  click("刷新设备");
  await screen.findByText(/登录状态已变化/);
  expect(screen.queryByText("WorkBuddy 设备")).toBeNull();
});

it("only allows revocation for expired devices", async () => {
  await open({...list,devices:[{...device,expires_at:1}]});
  expect((screen.getByText("手动续期") as HTMLButtonElement).disabled).toBe(true);
  expect((screen.getByText("管理权限") as HTMLButtonElement).disabled).toBe(true);
  click("撤销授权");
  expect(screen.getByText("确认撤销")).toBeTruthy();
});
