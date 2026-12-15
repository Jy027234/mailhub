import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ProjectSettings } from "./project-settings.js";
import type { ProjectSpec } from "./project-settings.js";

const account = {
  email_address: "operations@corp.example",
  imap_host: "imap.corp.example",
  auto_sync: false,
  connected: true,
};
const project: ProjectSpec = {
  code: "PRJ-01",
  name: "交付计划",
  alias: "project@corp.example",
  owner: "项目负责人",
  readers: ["readers"],
  reviewers: ["reviewers"],
};

function fill(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

afterEach(cleanup);

describe("project settings", () => {
  it("matches a personal provider, clears the authorization code and gates project setup", async () => {
    const onChange = vi.fn(async () => false);
    render(<ProjectSettings account={null} projects={[project]} onChange={onChange} onClose={() => {}} />);

    expect(screen.queryByRole("combobox", { name: "选择项目" })).toBeNull();
    fill("邮箱地址", "projects@foxmail.com");
    fill("邮箱授权码", "application-code");
    expect(screen.queryByLabelText("IMAP 服务器")).toBeNull();
    const form = screen.getByRole("form", { name: "连接专用邮箱" });
    fireEvent.click(within(form).getByLabelText("每 5 分钟自动同步"));
    fireEvent.click(within(form).getByRole("button", { name: "连接专用邮箱" }));

    expect(onChange).toHaveBeenCalledWith("/connect", {
      email_address: "projects@foxmail.com",
      authorization_code: "application-code",
      imap_host: "imap.qq.com",
      auto_sync: true,
    });
    expect((screen.getByLabelText("邮箱授权码") as HTMLInputElement).value).toBe("");
    expect((await screen.findByRole("alert")).textContent).toContain("邮箱连接未保存");
  });

  it("requires a complete server domain for a company mailbox", async () => {
    const onChange = vi.fn(async () => true);
    render(<ProjectSettings account={null} projects={[]} onChange={onChange} onClose={() => {}} />);

    fill("邮箱地址", "operations@corp.example");
    fill("邮箱授权码", "application-code");
    fill("IMAP 服务器", "imap.corp.example:143");
    fireEvent.click(screen.getByRole("button", { name: "连接专用邮箱" }));
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByRole("alert").textContent).toContain("完整 IMAP 服务器域名");

    fill("IMAP 服务器", "IMAP.CORP.EXAMPLE");
    fireEvent.click(screen.getByRole("button", { name: "连接专用邮箱" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("/connect", {
      email_address: account.email_address,
      authorization_code: "application-code",
      imap_host: account.imap_host,
      auto_sync: false,
    }));
  });

  it("requests separate automation and disconnect actions, requiring confirmation before switching email", async () => {
    const onChange = vi.fn(async () => true);
    const onClose = vi.fn();
    const view = render(<ProjectSettings account={account} projects={[project]} onChange={onChange} onClose={onClose} />);

    fireEvent.click(screen.getByLabelText("每 5 分钟自动同步"));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("/automation", { auto_sync: true }));
    fireEvent.click(screen.getByRole("button", { name: "解除授权" }));
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(screen.queryByLabelText("邮箱授权码")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "确认解除授权" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("/disconnect", {}));

    view.rerender(<ProjectSettings account={null} projects={[]} onChange={onChange} onClose={onClose} />);
    expect((screen.getByLabelText("邮箱地址") as HTMLInputElement).value).toBe("");
    expect((screen.getByLabelText("邮箱授权码") as HTMLInputElement).value).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "关闭设置" }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("blocks accidental overwrite and saves edits to the selected existing project", async () => {
    const onChange = vi.fn(async () => true);
    render(<ProjectSettings account={account} projects={[project]} onChange={onChange} onClose={() => {}} />);

    fill("选择项目", "/new");
    fill("项目编号", "prj-01");
    fill("项目名称", "重复编号");
    fireEvent.click(screen.getByRole("button", { name: "创建项目" }));
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByRole("alert").textContent).toContain("该项目编号已存在");

    fill("选择项目", "PRJ-01");
    expect((screen.getByLabelText("项目编号") as HTMLInputElement).readOnly).toBe(true);
    fill("项目名称", "交付计划更新");
    fireEvent.click(screen.getByText("负责人、别名与访问权限"));
    fill("读者主体 ID", "team one");
    fireEvent.click(screen.getByRole("button", { name: "保存项目变更" }));
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByRole("alert").textContent).toContain("主体 ID");

    fill("读者主体 ID", "team-one, team-two，team-one");
    fireEvent.click(screen.getByRole("button", { name: "保存项目变更" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("/configure", {
      ...project,
      name: "交付计划更新",
      readers: ["team-one", "team-two"],
    }));
  });
});
