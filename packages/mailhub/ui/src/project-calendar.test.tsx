import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { CalendarEvent, Discovery } from "./discovery-report.js";
import { ProjectCalendar } from "./project-calendar.js";

afterEach(cleanup);
it("lists the month's agenda by category and returns focus to the selected date after editing", () => {
  show([meeting, {...meeting, id:"m2", day:"2026-12-30", title:"交接",remind:true}]);
  fireEvent.click(screen.getByRole("button",{name:"议程"}));
  const selected = screen.getByRole("button",{name:/2026-12-15 1 项日程 07:30 项目评审/});
  expect(screen.getByRole("button",{name:/2026-12-30 1 项日程 07:30 交接 提醒/})).toBeTruthy();
  fireEvent.click(screen.getByRole("button",{name:/编辑日程.*项目评审/}));
  fireEvent.keyDown(screen.getByRole("form",{name:"日程编辑"}),{key:"Escape"});
  expect(document.activeElement).toBe(selected);
});
const day = "2026-12-15";
const meeting = { id: "m1", title: "项目评审", day, clock: "07:30" };
function show(events: CalendarEvent[], groups: Discovery["groups"] = [], open = vi.fn()) {
  const save = vi.fn(async () => true);
  const report: Discovery = {
    events, groups, priorities: [], title: "", scope: "", period: "", summary: "", model: "",
    as_of: day, business: 0, visible: 0, limits: "", markdown: "",
  };
  render(<ProjectCalendar report={report} tasks={[]} selectedDay={day} open={open}
    save={save} busy={false} setDay={vi.fn()} />);
  return save;
}

it("groups the selected day's mail by project and expands one summary independently of opening its source", () => {
  const open = vi.fn();
  const progress = "确认申请范围、核对附件与签字。".repeat(6);
  const source = {id:"a", date:"12-15 01:31", direction:"收件", subject:"初审", label:"材料", progress};
  show([], [{name:"海外服务点验收", latest:day, category:"", status:"", summary:"", detail:"", action:"",
    sources:[{...source,id:"b",date:"12-15 01:33",subject:"补交"}, source,
      {...source,id:"c",date:"12-14 10:00",subject:"昨日来信"}]}], open);
  expect(screen.getByRole("heading", {name:"海外服务点验收"})).toBeTruthy();
  expect(screen.getByText("2 封邮件")).toBeTruthy();
  expect(screen.getAllByRole("time").map(el=>el.textContent)).toEqual(["01:31","01:33"]);
  expect(screen.queryByText("昨日来信")).toBeNull();
  expect(screen.queryByText(progress)).toBeNull();
  const toggle = screen.getAllByRole("button", {name:"展开全文"})[0];
  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  expect(screen.getByText(progress)).toBeTruthy();
  fireEvent.click(toggle);
  expect(screen.queryByText(progress)).toBeNull();
  expect(open).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", {name:"查看原件 · 01:33 补交"}));
  expect(open).toHaveBeenCalledWith("b");
});

it("warns on coincident starts and distinguishes the edited event, all-day slots and other dates", () => {
  const save = show([meeting, { ...meeting, title: "全天出差", clock: "", id: "m2" },
    { ...meeting, title: "次日复核", day: "2026-12-16", id: "m3" }]);
  fireEvent.click(screen.getByRole("button", { name: /编辑日程.*全天出差/ }));
  expect(screen.queryByRole("alert")).toBeNull();
  fireEvent.change(screen.getByLabelText(/时间（留空为全天）/), { target: { value: "07:30" } });
  expect(screen.getByRole("alert").textContent).toContain("项目评审");
  expect(screen.getByRole("alert").textContent).not.toContain("次日复核");
  fireEvent.change(screen.getByLabelText("日期"), { target: { value: "2026-12-16" } });
  expect(screen.getByRole("alert").textContent).toContain("次日复核");
  fireEvent.click(screen.getByText("取消"));
  fireEvent.click(screen.getByRole("button", { name: /新建日程/ }));
  expect(screen.getByRole("alert").textContent).toContain("全天出差");
  expect(save).not.toHaveBeenCalled();
});

it("marks saved conflicts and exports escaped, folded, timezone-safe ICS across months", () => {
  const title = "验收,签字;清单\\记录\r\nEND:VEVENT" + "日期🙂".repeat(8);
  show([meeting, { ...meeting, id: "m2", title }, { ...meeting, id: "m3", day: "2027-01-01", clock: "" }]);
  expect(screen.getByRole("button", { name: day + " 2 项日程，时间冲突" })).toBeTruthy();
  expect(screen.getAllByRole("button", { name: /编辑日程 · 时间冲突/ })).toHaveLength(2);
  const link = screen.getByRole<HTMLAnchorElement>("link", { name: /导出全部日程/ });
  expect(link.download).toMatch(/\.ics$/);
  const ics = decodeURIComponent(link.href.split(",")[1]);
  expect(ics.endsWith("END:VCALENDAR\r\n")).toBe(true);
  for (const line of ics.split("\r\n")) expect(new TextEncoder().encode(line).length).toBeLessThanOrEqual(75);
  const plain = ics.replaceAll("\r\n ", "");
  expect(plain.match(/\r\nEND:VEVENT\r\n/g)).toHaveLength(3);
  expect(plain).toContain("UID:m1@mailhub.local");
  expect(plain).toContain("DTSTART:20261214T233000Z");
  expect(plain).toContain("DTSTART;VALUE=DATE:20270101");
  expect(plain).toContain("SUMMARY:验收\\,签字\\;清单\\\\记录\\nEND:VEVENT" + "日期🙂".repeat(8));
  expect(plain).not.toContain("VALARM");
});

it("keeps valid events exportable when a saved day or time is invalid", () => {
  show([meeting, {...meeting, id:"m2", day:"2026-02-29"}, {...meeting, id:"m3", clock:"24:00"}]);
  const ics = decodeURIComponent(screen.getByRole<HTMLAnchorElement>("link",{name:/导出.*日程/}).href);
  expect(ics).toContain("UID:m1@mailhub.local");
  expect(ics).not.toContain("UID:m2@");
  expect(ics).not.toContain("UID:m3@");
  expect(screen.getByText(/2 项日程.*未导出/)).toBeTruthy();
});

it("requires a Beijing time for explicit reminders and explains local-only delivery", async () => {
  const save = show([]);
  fireEvent.click(screen.getByRole("button", {name:/新建日程/}));
  fireEvent.change(screen.getByLabelText("日程名称"), {target:{value:"核对交接"}});
  const mode = screen.getByLabelText(/提醒方式/);
  expect((mode as HTMLSelectElement).value).toBe("off");
  fireEvent.change(mode, {target:{value:"on"}});
  fireEvent.click(screen.getByText("保存"));
  expect(save).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText(/时间（留空为全天）/), {target:{value:"08:15"}});
  expect(screen.getByText(/北京时间 2026-12-15 08:15.*仅在本机记录/)).toBeTruthy();
  fireEvent.click(screen.getByText("保存"));
  await screen.findByRole("button", {name:/新建日程/});
  expect(save).toHaveBeenCalledWith("event", {day,title:"核对交接",clock:"08:15",remind:true,remove:false});
});
