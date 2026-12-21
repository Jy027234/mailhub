import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { AssistantPanel, type AssistantRequest } from "./assistant-panel.js";

afterEach(cleanup);

type Personal = Awaited<ReturnType<AssistantRequest>>;
function panel(items: Personal["items"], overrides: Partial<Personal> = {}) {
  const data: Personal = {
    engine: "", version: 1, scope: "s", account: "a", paused: false, temporary: false, muted: false,
    auto: false, auto_style: false, items, reminders: [], references: [],
    projects: [{ id: "alpha", name: "项目甲", status: "", sources: [] }],
    ...overrides,
  };
  const change = vi.fn(async () => false);
  const open = vi.fn();
  const view = (data: Personal) => (
    <AssistantPanel initialTab={0} model={{ data, change, busy: "", error: "", reload: vi.fn() }} open={open} />
  );
  const { rerender } = render(view(data));
  return { change, open, refresh: () => rerender(view({ ...data, version: data.version + 1 })) };
}

const learned: Personal["items"][number] = {
  id: "1", availability: "自动生效", kind: "relationship", text: "小王对接采购",
  confirmed: false, project: "", origin: "项目邮件", reason: "", replaces: "",
  evidence: ["mail"], updated: "2026-01-01",
};

it("requires opt-in for additional alerts and distinguishes postponed, handled and unconfirmed reminders", () => {
  const task = {
    task: "task", group: "alpha", source: "", role: "", project: "项目甲",
    estimated: false, due: "2026-01-01", dismissed: false,
  };
  const { change } = panel([], {
    channels: ["wecom", "dingtalk"], channel: "wecom",
    notification: { day: "2026-01-02", channel: "dingtalk", result: "送达未确认", count: 1, incremental: true },
    reminders: [
      { ...task, id: "a", text: "处理订单", high: true, overdue: true },
      { ...task, id: "b", text: "补交文件", dismissed: true, snooze: "2026-01-02T15:23+08:00" },
      { ...task, id: "c", text: "确认报价", dismissed: true },
    ],
  });
  fireEvent.click(screen.getByRole("button", { name: "提醒 1" }));
  const frequency = screen.getByLabelText<HTMLSelectElement>("推送频率");
  expect(frequency.value).toBe("daily");
  expect(screen.getByText(/钉钉 · 加推 1 项 · 送达未确认/).textContent).toContain("不自动重试");
  fireEvent.change(frequency, { target: { value: "both" } });
  expect(change).toHaveBeenCalledWith("delivery", { id: "both" });
  expect(screen.getByText(/已逾期 · 待处理/)).toBeTruthy();
  fireEvent.click(screen.getByText("两小时后提醒"));
  expect(change).toHaveBeenCalledWith("snooze", { id: "a" });
  const filter = screen.getByLabelText("筛选提醒");
  fireEvent.change(filter, { target: { value: "稍后提醒" } });
  expect(screen.getByText(/稍后提醒 · 01-02 15:23/)).toBeTruthy();
  expect(screen.queryByText("确认报价")).toBeNull();
  fireEvent.change(filter, { target: { value: "已处理提醒" } });
  expect(screen.getByText("确认报价")).toBeTruthy();
  fireEvent.click(screen.getByText("恢复"));
  expect(change).toHaveBeenCalledWith("restore", { id: "c" });
  const ics = decodeURIComponent(screen.getByRole<HTMLAnchorElement>("link", { name: "导入日历" }).href);
  expect(ics).toContain("TRIGGER:-PT15M");
});

it.each([null, "", "未标日期", "2026-02-29", "2026-13-01"])("keeps undated priority reviews actionable and out of the calendar (due: %s)", due => {
  const { open, change } = panel([], {
    reminders: [{
      id: "review1", kind: "review", task: "task", group: "alpha", source: "mail", role: "",
      project: "项目甲", text: "核对报价", high: true, due, estimated: !!due, overdue: !!due, dismissed: false,
    }],
  });
  fireEvent.click(screen.getByRole("button", { name: "提醒 1" }));
  const row = within(screen.getByRole("article"));
  expect(row.getByText("未排期 · 建议复核 · 待处理")).toBeTruthy();
  expect(row.queryByText(/到期|逾期|预估/)).toBeNull();
  expect(row.queryByRole("link", { name: "导入日历" })).toBeNull();
  fireEvent.click(row.getByText(/查看原件/));
  expect(open).toHaveBeenCalledWith("mail");
  fireEvent.click(row.getByText("两小时后提醒"));
  expect(change).toHaveBeenCalledWith("snooze", { id: "review1" });
  fireEvent.click(row.getByText("忽略本次"));
  expect(change).toHaveBeenCalledWith("dismiss", { id: "review1" });
});

it("shows a usable summary, opens its source and lets the user correct it", () => {
  const { open, change } = panel([
    learned,
    { ...learned, id: "2", text: "已过期信息", availability: "已到期", confirmed: true },
    { ...learned, id: "3", text: "可能负责交付", availability: "暂定参考", kind: "role" },
  ]);
  expect(screen.queryByText("已过期信息")).toBeNull();
  expect(screen.getByText(/初步判断/)).toBeTruthy();
  fireEvent.click(screen.getByText(learned.text));
  const expanded = within(screen.getByText(learned.text).closest<HTMLDetailsElement>("details[open]")!);
  fireEvent.click(expanded.getByRole("button", { name: /查看原件/ }));
  expect(open).toHaveBeenCalledWith("mail");
  fireEvent.click(expanded.getByRole("button", { name: "纠正" }));
  fireEvent.change(screen.getByLabelText("记忆内容"), { target: { value: "小王对接销售" } });
  fireEvent.click(screen.getByText("保存并确认"));
  expect(change).toHaveBeenCalledWith("save", expect.objectContaining({ id: "1", text: "小王对接销售" }));
});

it("separates confirmed, learned and inactive records and searches by origin", () => {
  panel([learned,
    {...learned, id:"2", text:"按月汇报", availability:"已确认", confirmed:true, origin:"本人说明"},
    {...learned, id:"3", text:"旧要求", availability:"已停用", confirmed:true},
  ]);
  fireEvent.click(screen.getByText("管理记忆"));
  const select=screen.getByLabelText("筛选记忆");
  for (const [value,label] of [["confirmed","按月汇报"],["learned",learned.text],["inactive","旧要求"]]) {
    fireEvent.change(select,{target:{value}});
    expect(screen.getByText(label)).toBeTruthy();
    expect(screen.getAllByText("查看依据")).toHaveLength(1);
  }
  fireEvent.change(select,{target:{value:"all"}});
  fireEvent.change(screen.getByLabelText("搜索记忆"),{target:{value:"本人说明"}});
  expect(screen.getByText("按月汇报")).toBeTruthy();
  expect(screen.queryByText(learned.text)).toBeNull();
});

it("limits conflict review to items needing verification and respects manual settings", () => {
  const { change } = panel([
    learned,
    { ...learned, id: "4", availability: "待核实", text: "小张对接采购", question: "采购联系人换了吗？" },
  ]);
  fireEvent.click(screen.getByText("核实冲突"));
  expect(screen.queryByText(learned.text)).toBeNull();
  fireEvent.click(screen.getByText("确认"));
  expect(change).toHaveBeenCalledWith("accept", { id: "4" });
  fireEvent.change(screen.getByLabelText("筛选记忆"), { target: { value: "active" } });
  fireEvent.click(screen.getByText("停用"));
  expect(change).toHaveBeenCalledWith("disable", { id: "1" });
  fireEvent.click(screen.getByText("学习与清除设置"));
  expect(screen.getAllByRole("checkbox", { checked: false })).toHaveLength(2);
});

it("preserves handover when changing expiry and allows explicit role and reminder edits", () => {
  const { change } = panel([{
    ...learned, kind: "role", project: "alpha", text: "采购交给小王", confirmed: true,
    availability: "已确认", ownership: "observer", risks_only: true,
  }]);
  fireEvent.click(screen.getByText("管理记忆"));
  expect(screen.getByText(/采购交给小王 · 已交接或仅关注 · 只提醒重大风险/)).toBeTruthy();
  fireEvent.click(screen.getByText("修改"));
  const role = screen.getByLabelText<HTMLSelectElement>("项目角色");
  const risk = screen.getByLabelText<HTMLInputElement>("只提醒重大风险");
  expect(role.value).toBe("observer");
  expect(risk.checked).toBe(true);
  fireEvent.change(screen.getByLabelText("有效至"), { target: { value: "2099-01-01" } });
  fireEvent.click(screen.getByText("保存并确认"));
  expect(change).toHaveBeenCalledWith("save", expect.objectContaining({
    id: "1", project: "alpha", ownership: "observer", risks_only: true, expires: "2099-01-01",
  }));
  fireEvent.change(role, { target: { value: "owner" } });
  fireEvent.click(risk);
  fireEvent.click(screen.getByText("保存并确认"));
  expect(change).toHaveBeenLastCalledWith("save", expect.objectContaining({ ownership: "owner", risks_only: false }));
  fireEvent.change(screen.getByLabelText("记忆类型"), { target: { value: "focus" } });
  expect(screen.queryByLabelText("只提醒重大风险")).toBeNull();
  fireEvent.click(screen.getByText("保存并确认"));
  expect(change).toHaveBeenLastCalledWith("save", expect.not.objectContaining({ ownership: expect.anything() }));
});

it("never assumes responsibility for a legacy role or overwrites refreshed data with a stale edit", () => {
  const { change, refresh } = panel([{ ...learned, kind: "role", project: "alpha" }]);
  fireEvent.click(screen.getByText("管理记忆"));
  fireEvent.click(screen.getByText("修改"));
  expect(screen.getByLabelText<HTMLSelectElement>("项目角色").value).toBe("unknown");
  refresh();
  expect(screen.getByRole("alert").textContent).toContain("资料已更新");
  fireEvent.click(screen.getByText("保存并确认"));
  expect(change).not.toHaveBeenCalled();
});
