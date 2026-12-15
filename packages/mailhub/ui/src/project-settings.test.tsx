import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ProjectSettings } from "./project-settings.js";
import type { ProjectSpec } from "./project-settings.js";
import { ProjectPanel } from "./project-panel.js";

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
      agent: {
        responsibility: "", kinds: ["plan", "risk", "progress", "done", "cancelled"],
        include_attachments: true, cadence: "manual", report_time: "18:00",
      },
    }));
  });

  it("edits the selected project's scope, requires a change type and keeps the access lists", async () => {
    const onChange = vi.fn(async () => true);
    render(<ProjectSettings account={account} projects={[project]} selectedCode={project.code} onChange={onChange} onClose={() => {}} />);
    fireEvent.click(screen.getByText("项目 Agent 职责与汇报"));
    fill("Agent 职责", "核对交付风险");
    for (const label of ["计划变更", "风险提示", "进展", "完成", "取消"]) {
      fireEvent.click(screen.getByRole("checkbox", { name: label }));
    }
    fireEvent.click(screen.getByRole("button", { name: "保存项目变更" }));
    expect(screen.getByRole("alert").textContent).toContain("至少选择一种");
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByLabelText("风险提示"));
    fireEvent.click(screen.getByLabelText("将附件提取文本交给模型分析"));
    fill("汇报节奏", "week");
    fill("生成时间（北京时间）", "16:30");
    fireEvent.click(screen.getByRole("button", { name: "保存项目变更" }));
    await waitFor(() => expect(onChange).toHaveBeenCalledWith("/configure", {
      ...project,
      agent: {
        responsibility: "核对交付风险", kinds: ["risk"], include_attachments: false,
        cadence: "week", report_time: "16:30",
      },
    }));
  });

  it("distinguishes the local snapshot from the live report and reopens this project's policy", async () => {
    const dashboard = {
      account, selected: project.code, coverage: {}, unassigned: [],
      projects: [{...project, agent: {
        responsibility: "跟踪验收", kinds: ["plan"], include_attachments: false, cadence: "day", report_time: "18:00",
      }}],
      report: {period: "week", date: "2026-12-15", text: "最新已确认事项", items: [], changes: [], history: [], pending: []},
      scheduled_report: {period: "day", date: "2026-12-15", generated_at: "2026-12-15T18:03:10+08:00", text: "定时确认事项"},
    };
    render(<ProjectPanel api={async <T,>() => dashboard as T} code={project.code} period="week" onCode={vi.fn()}
      onPeriod={vi.fn()} onGateway={vi.fn()} onSource={vi.fn()} onUnauthorized={vi.fn()} model="model" refreshKey={0}/>);
    await screen.findByText("最新已确认事项");
    expect(screen.getByText(/跟踪验收.*仅主题与正文.*每日 18:00/)).toBeTruthy();
    fireEvent.click(screen.getByText(/上次自动生成的日报.*18:03/));
    const link = screen.getByRole("link", {name: "下载定时报告"});
    expect(decodeURIComponent(link.getAttribute("href")!)).toContain("定时确认事项");
    expect(link.getAttribute("download")).toBe("PRJ-01-2026-12-15-定时日报.txt");
    fireEvent.click(screen.getByRole("button", {name: "项目设置"}));
    fireEvent.click(screen.getByText("项目 Agent 职责与汇报"));
    expect((screen.getByLabelText("Agent 职责") as HTMLTextAreaElement).value).toBe("跟踪验收");
    expect((screen.getByLabelText("汇报节奏") as HTMLSelectElement).value).toBe("day");
    expect((screen.getByLabelText("风险提示") as HTMLInputElement).checked).toBe(false);
  });
});
