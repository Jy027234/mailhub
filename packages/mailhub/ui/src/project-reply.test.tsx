import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ProjectPanel, type ProjectRequest } from "./project-panel.js";

afterEach(cleanup);

it("saves only a scoped, versioned draft and keeps a superseded plan read-only", async () => {
  const draft = {draft_id:"draft", task_id:"task", change_id:"change", revision:1, subject:"回复：验收", body:"原文"};
  const dashboard = {
    account:{email_address:"work@example.test", scope:"scope"}, selected:"DEMO", coverage:{}, unassigned:[],
    projects:[{code:"DEMO",name:"交付"}], reply_drafts:[draft],
    report:{period:"week",date:"2026-12-20",text:"本期",items:[{topic:"验收", revision:"change", source:"17"}],
      changes:[],history:[{id:"change", source:"17",status:"approved"}],pending:[]},
  };
  const writes: unknown[] = [];
  const api: ProjectRequest = async <T,>(path: string, options?: {method?:string;body?:unknown}) => {
    if (options) {
      writes.push({path,...options});
      draft.revision++;
      draft.body = "核实后的回复";
    }
    return dashboard as T;
  };
  const props = {api, code:"DEMO", period:"week" as const, onCode:vi.fn(), onPeriod:vi.fn(), onGateway:vi.fn(),
    onSource:vi.fn(), onUnauthorized:vi.fn(), model:"model", refreshKey:0};
  const {rerender} = render(<ProjectPanel {...props}/>);
  fireEvent.click(await screen.findByText(/回复：验收 · 待核对/));
  fireEvent.click(screen.getByRole("button",{name:"核对原件"}));
  expect(props.onSource).toHaveBeenCalledWith("DEMO","17");
  fireEvent.change(screen.getByLabelText("正文"), {target:{value:"核实后的回复"}});
  fireEvent.click(screen.getByRole("button",{name:"保存草稿"}));
  await screen.findByText("已保存项目回复草稿，未发送。");
  expect(writes).toEqual([{path:"/DEMO/reply-drafts/change", method:"POST",
    body:{scope:"scope",revision:1,subject:draft.subject,body:"核实后的回复"}}]);
  expect(screen.queryByRole("button",{name:/发送/})).toBeNull();
  dashboard.report.items[0]!.revision = "replacement";
  rerender(<ProjectPanel {...props} refreshKey={1}/>);
  await screen.findByText(/仅供查阅/);
  expect(screen.getByLabelText("正文").hasAttribute("readonly")).toBe(true);
  expect(screen.queryByRole("button",{name:"保存草稿"})).toBeNull();
});
