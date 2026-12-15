import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MailboxPanel } from "./mailbox-panel.js";
import type { WorkspaceRequest } from "./resume-screening.js";

afterEach(cleanup);

function panel(count=31) {
  const rows = Array.from({ length:count }, (_, i) => ({
    id:String(i), folder:"in", name:"王", address:"wang@example.test", subject:"项目 "+i, date:"",
  }));
  const open = vi.fn();
  const request = vi.fn(async (_, { body }) => {
    const items = body.selected_only ? rows.filter(r=>body.selected_only.includes(r.id)) : rows;
    const time = body.group_by==="time";
    const offset = (body.member_page-1)*30;
    return {
      folders:[{ref:"in",name:"收件箱",status:"ready",count,reported:count}],
      loading:false, failed:false, total:count, matched:items.length, page:1, page_size:30,
      items:time ? items.slice(0,30) : [], group_count:time ? 0 : 1,
      groups:time ? [] : [{ref:"g", label:"wang@example.test", latest:items[0], count:items.length,
        ids:items.length>500 ? [] : items.map(item=>item.id),
        items:body.expanded ? items.slice(offset,offset+30) : [], member_page:body.member_page}],
    };
  });
  const onUnauthorized = vi.fn();
  function Host() {
    const [selected, setSelected] = useState<string[]>([]);
    return <MailboxPanel request={request as WorkspaceRequest} selected={selected}
      onSelection={setSelected} open={open} onUnauthorized={onUnauthorized}/>;
  }
  render(<Host/>);
  return {open, request};
}

it("selects the whole group, reviews selected messages and opens a member on page two", async ()=>{
  const {open, request} = panel();
  fireEvent.click(await screen.findByLabelText("选择邮件 王 项目 0"));
  expect(screen.getByText(/共选 1 封/)).toBeTruthy();
  fireEvent.click(screen.getByText("按发件人"));
  const checkbox = await screen.findByLabelText(/选择整组/) as HTMLInputElement;
  expect(checkbox.indeterminate).toBe(true);
  fireEvent.click(checkbox);
  expect(screen.getByText(/共选 31 封/)).toBeTruthy();
  fireEvent.click(screen.getByText("wang@example.test"));
  fireEvent.click(await screen.findByLabelText("组内下一页"));
  fireEvent.click(await screen.findByText("项目 30"));
  expect(open).toHaveBeenCalledWith("30");
  fireEvent.click(screen.getByLabelText("选择邮件 王 项目 30"));
  fireEvent.click(screen.getByText("仅看已选"));
  await waitFor(()=>expect(request.mock.calls.at(-1)?.[1].body.selected_only).toHaveLength(30));
  fireEvent.click(screen.getByText("清空选择"));
  expect(screen.queryByText(/共选/)).toBeNull();
});

it("keeps oversized groups available for individual selection", async ()=>{
  panel(501);
  fireEvent.click(await screen.findByText("按发件人"));
  await screen.findByText(/无法整组选取/);
  expect((screen.getByLabelText(/选择整组/) as HTMLInputElement).disabled).toBe(true);
  fireEvent.click(screen.getByText("wang@example.test"));
  fireEvent.click(await screen.findByLabelText("选择邮件 王 项目 1"));
  expect(screen.getByText(/共选 1 封/)).toBeTruthy();
});
