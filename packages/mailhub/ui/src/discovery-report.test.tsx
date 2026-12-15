import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { DiscoveryReport, type Discovery } from "./discovery-report.js";
import { Desk } from "./workday.js";

afterEach(cleanup);

it("groups priority actions without losing their source, task context or weekly progress", () => {
  const ask = vi.fn(), open = vi.fn();
  const first = {title:"认证申请",id:"1",source:"a",text:"发送授权函"};
  const second = {...first,id:"2",source:"b",text:"索取回执",reason:"收件未确认"};
  const report:Discovery = {
    title:"报告", as_of:"2026-12-15", scope:"", period:"", summary:"", model:"", business:2, visible:2, limits:"", markdown:"",
    priorities:[first, second, {...first}],
    agenda:{news:[], stalled:[], paused:false, meta:{}, week:"认证申请：收到模板；下一步：确认签署。\n报价：12:30 收到更新。"},
    groups:[{name:first.title, category:"认证", status:"待确认", latest:"2026-12-15", summary:"", detail:"", action:"",
      sources:[first,second].map(p=>({id:p.source,subject:p.text,label:"",direction:"收件",date:"12-15 11:10"})),
      tasks:[first,second].map(p=>({...p,done:false,due:null,estimated:false}))}],
  };
  render(<Desk.Provider value={{ask,refresh:vi.fn(),personal:{data:undefined,busy:"",error:"",change:vi.fn(),reload:vi.fn()}}}>
    <DiscoveryReport report={report} tab="summary" open={open} save={vi.fn()} busy={false} model="" onGateway={vi.fn()}/>
  </Desk.Provider>);
  const cards = within(screen.getByRole("region",{name:"优先跟进"}));
  expect(cards.getAllByRole("article")).toHaveLength(1);
  expect(cards.getAllByRole("listitem")).toHaveLength(2);
  fireEvent.click(cards.getByRole("button",{name:/查看原件 1/}));
  expect(open).toHaveBeenCalledWith("a");
  fireEvent.click(cards.getByRole("button",{name:/任务 2/}));
  expect(cards.getByText(second.reason)).toBeTruthy();
  fireEvent.click(cards.getByRole("button",{name:/查看原件 2/}));
  expect(open).toHaveBeenLastCalledWith("b");
  fireEvent.click(within(cards.getByRole("list").parentElement!).getByRole("button",{name:"交给 Frontdesk"}));
  expect(ask).toHaveBeenCalledWith(expect.objectContaining({source:"b",task:"2"}));
  fireEvent.click(screen.getByText("查看周报"));
  expect(screen.queryByRole("region",{name:"优先跟进"})).toBeNull();
  expect(screen.getByRole("heading",{name:"认证申请"})).toBeTruthy();
  expect(screen.getByText("下一步").parentElement?.textContent).toContain("确认签署。");
  expect(screen.getByText("12:30 收到更新。")).toBeTruthy();
  fireEvent.click(screen.getByText("返回今日"));
  expect(screen.getByRole("region",{name:"优先跟进"})).toBeTruthy();
});
