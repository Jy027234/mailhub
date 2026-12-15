import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { GatewayProfiles } from "./gateway-profiles.js";
import type { WorkspaceRequest } from "./resume-screening.js";

afterEach(cleanup);
const current = { id: "original", current: true, model: "alpha", name: "", base_url: "https://alpha.test/v1" };
const other = { id: "other", current: false, model: "beta", name: "备选", base_url: "https://beta.test/v1" };

function panel() {
  const request = vi.fn().mockResolvedValueOnce({ profiles: [current] });
  const onUpdated = vi.fn(async () => {});
  const onUnauthorized = vi.fn();
  render(<GatewayProfiles request={request as WorkspaceRequest} gateway={{ status: "ready" }} onUnauthorized={onUnauthorized} onUpdated={onUpdated}/>);
  return { request, onUpdated, onUnauthorized };
}

it("tests a new model without changing the current one and confirms deletion", async () => {
  const { request, onUpdated } = panel();
  fireEvent.click(await screen.findByText("新增模型"));
  fireEvent.change(screen.getByLabelText("基础地址"), {target:{value:other.base_url}});
  fireEvent.change(screen.getByLabelText("模型 ID"), {target:{value:other.model}});
  fireEvent.change(screen.getByLabelText("API 密钥"), {target:{value:"private"}});
  request.mockResolvedValueOnce({profiles:[current, other]});
  fireEvent.click(screen.getByText("测试并保存"));
  await screen.findByText("备选");
  expect(request).toHaveBeenLastCalledWith("/gateway/profiles", {method:"POST", body:{
    base_url:other.base_url, model:"beta", api_key:"private", name:"",
  }});
  expect(screen.queryByDisplayValue("private")).toBeNull();
  expect(onUpdated).toHaveBeenCalledOnce();
  request.mockRejectedValueOnce({code:"model_gateway_auth_failed"});
  fireEvent.click(screen.getByText("测试并切换"));
  expect((await screen.findByRole("alert")).textContent).toContain("认证失败");
  expect(screen.getByText("alpha").parentElement?.dataset.current).toBe("true");
  fireEvent.click(screen.getByText("删除"));
  request.mockResolvedValueOnce({profiles:[current]});
  fireEvent.click(screen.getByText("确认删除"));
  await waitFor(() => expect(screen.queryByText("备选")).toBeNull());
  expect(request).toHaveBeenLastCalledWith("/gateway/profiles/other", {method:"DELETE"});
});

it("requires a fresh key on URL changes and handles expired sessions", async () => {
  const { request, onUnauthorized } = panel();
  fireEvent.click(await screen.findByText("编辑"));
  const key = screen.getByLabelText<HTMLInputElement>("API 密钥");
  expect(key.required).toBe(false);
  fireEvent.change(key, {target:{value:"one"}});
  fireEvent.change(screen.getByLabelText("基础地址"), {target:{value:other.base_url}});
  expect(key.value).toBe("");
  expect(key.required).toBe(true);
  fireEvent.click(screen.getByText("取消"));
  request.mockRejectedValueOnce({status:401});
  fireEvent.click(screen.getByText("测试连接"));
  await waitFor(() => expect(onUnauthorized).toHaveBeenCalledOnce());
});
