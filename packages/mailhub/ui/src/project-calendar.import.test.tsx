import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ProjectCalendar, type PreviewCalendar } from "./project-calendar.js";

afterEach(cleanup);

it("previews before confirming the exact file and skips protected events", async () => {
  const save = vi.fn(async () => true);
  const preview = vi.fn<PreviewCalendar>(async () => ({
    revision:"test",
    rows:[{action:"更新",title:"复核",day:"2026-12-17",before:"原计划"},
      {action:"跳过",title:"讨论",reason:"本地已编辑"}],
  }));
  render(<ProjectCalendar previewCalendar={preview} tasks={[]} open={vi.fn()} setDay={vi.fn()} save={save} busy={false}/>);
  fireEvent.click(screen.getByText("导入或更新日程（ICS）"));
  const input = screen.getByLabelText("选择 ICS 文件");
  fireEvent.change(input,{target:{files:[{size:524289}]}});
  expect(screen.getByRole("alert").textContent).toContain("512 KB");
  expect(preview).not.toHaveBeenCalled();
  fireEvent.change(input,{target:{files:[{size:3,arrayBuffer:async()=>new TextEncoder().encode("ics").buffer}]}});
  expect(await screen.findByText(/本地已编辑/)).toBeTruthy();
  expect(preview).toHaveBeenCalledWith("ics");
  expect(save).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("确认写入 1 项"));
  expect(await screen.findByText(/已写入本机日历 1 项，跳过 1 项/)).toBeTruthy();
  expect(save).toHaveBeenCalledWith("calendar-import",{text:"ics",revision:"test"});
});
