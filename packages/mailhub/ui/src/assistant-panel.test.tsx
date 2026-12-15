import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { AssistantPanel, type AssistantRequest } from "./assistant-panel.js";

afterEach(cleanup);

type Personal = Awaited<ReturnType<AssistantRequest>>;
function panel(items: Personal["items"]) {
  const data: Personal = {
    engine: "", version: 1, scope: "s", account: "a", paused: false, temporary: false, muted: false,
    auto: false, auto_style: false, items, projects: [], reminders: [], references: [],
  };
  const change = vi.fn(async () => false);
  const open = vi.fn();
  render(<AssistantPanel initialTab={0} model={{ data, change, busy: "", error: "", reload: vi.fn() }} open={open} />);
  return { change, open };
}

const learned: Personal["items"][number] = {
  id: "1", availability: "自动生效", kind: "relationship", text: "小王对接采购",
  confirmed: false, project: "", origin: "项目邮件", reason: "", replaces: "",
  evidence: ["mail"], updated: "2026-01-01",
};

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
