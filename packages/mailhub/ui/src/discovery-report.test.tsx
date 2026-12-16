import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { DiscoveryReport, type Discovery } from "./discovery-report.js";
import { Desk } from "./workday.js";

afterEach(cleanup);

it("files one reviewed original, retains correction controls and blocks changes while tracking", () => {
  const source = {id:"61", date:"12-14 14:32", subject:"交接确认", direction:"收件", label:"项目归属待核对"};
  const report:Discovery = {
    title:"报告", as_of:"2026-12-15", scope:"", period:"", summary:"", model:"", business:0, visible:1, limits:"", markdown:"",
    priorities:[], review:[source], groups:[{id:"e3ab1234cd56",name:"采购",category:"项目",status:"待核对",latest:"2026-12-14",
      summary:"",detail:"",action:"",sources:[],tasks:[]}],
  };
  const tracking = {enabled:true,running:false,last_sync:null,remaining:0,interval:5,folders:["收件"],retry:0,error:null,
    excluded:0,duplicates:0,oversize:0,scope:"workspace"};
  const save = vi.fn(async()=>true), open = vi.fn();
  const props = {report, tracking, open, save, tab:"summary" as const, busy:false, model:"", onGateway:vi.fn()};
  const {rerender} = render(<DiscoveryReport {...props}/>);
  fireEvent.click(screen.getByText(/归属待核对 · 1 封/));
  fireEvent.click(screen.getByRole("button",{name:/交接确认/}));
  expect(open).toHaveBeenCalledWith(source.id);
  const select = screen.getByRole("combobox", {name:"选择归属项目 · 交接确认"});
  const submit = screen.getByRole("button",{name:"归入项目"});
  expect(submit.hasAttribute("disabled")).toBe(true);
  fireEvent.change(select,{target:{value:report.groups[0].id}});
  fireEvent.click(submit);
  expect(save).toHaveBeenLastCalledWith("assignment",{id:source.id,action:"existing",project:report.groups[0].id});
  fireEvent.change(select,{target:{value:"new"}});
  const create = screen.getByRole("button",{name:"新建并归入"});
  expect(create.hasAttribute("disabled")).toBe(true);
  fireEvent.change(screen.getByLabelText("新项目名称 · 交接确认"),{target:{value:" 新交接 "}});
  fireEvent.click(create);
  expect(save).toHaveBeenLastCalledWith("assignment",{id:source.id,action:"new",name:"新交接"});
  fireEvent.click(screen.getByRole("button",{name:"忽略"}));
  expect(save).toHaveBeenLastCalledWith("assignment",{id:source.id,action:"ignore"});
  const resolved = {...report,review:[],assignments:[{...source,token:"decision",project:""}]};
  rerender(<DiscoveryReport {...props} report={resolved} tracking={{...tracking,running:true}}/>);
  expect(screen.getByText(/已忽略/)).toBeTruthy();
  expect(screen.getByRole("button",{name:"撤销"}).hasAttribute("disabled")).toBe(true);
  rerender(<DiscoveryReport {...props} report={resolved}/>);
  fireEvent.click(screen.getByRole("button",{name:"撤销"}));
  expect(save).toHaveBeenLastCalledWith("assignment",{id:source.id,action:"undo",token:"decision"});
});

it("groups priority actions without losing their source, task context or weekly progress", () => {
  const ask = vi.fn(), open = vi.fn();
  const first = {title:"认证申请",id:"1",source:"a",text:"发送授权函"};
  const second = {...first,id:"2",source:"b",text:"索取回执",reason:"收件未确认"};
  const third = {...first,id:"3",source:"c",text:"核对交付日期"};
  const report:Discovery = {
    title:"报告", as_of:"2026-12-15", scope:"", period:"", summary:"", model:"", business:2, visible:2, limits:"", markdown:"",
    priorities:[first, second, {...first}, third],
    agenda:{news:[], stalled:[], paused:false, meta:{}, week:"认证申请：收到模板；下一步：确认签署。\n报价：12:30 收到更新。"},
    groups:[{name:first.title, category:"认证", status:"待确认", latest:"2026-12-15", summary:"", detail:"", action:"",
      sources:[first,second,third].map(p=>({id:p.source,subject:p.text,label:"",direction:"收件",date:"12-15 11:10"})),
      tasks:[first,second,third].map(p=>({...p,done:false,due:null,estimated:false}))},
      {name:"询价",category:"采购",priority_mark:"lower",status:"",latest:"2026-12-15",summary:"",detail:"",action:"",sources:[],tasks:[]}],
  };
  render(<Desk.Provider value={{ask,refresh:vi.fn(),personal:{data:undefined,busy:"",error:"",change:vi.fn(),reload:vi.fn()}}}>
    <DiscoveryReport report={report} tab="summary" open={open} save={vi.fn()} busy={false} model="" onGateway={vi.fn()}/>
  </Desk.Provider>);
  const cards = within(screen.getByRole("region",{name:"优先跟进"}));
  expect(cards.getAllByRole("article")).toHaveLength(1);
  expect(cards.getAllByRole("listitem")).toHaveLength(2);
  expect(screen.getByText("询价").closest(".work-category")?.hasAttribute("open")).toBe(true);
  expect(screen.getByText("询价").closest("details")?.hasAttribute("open")).toBe(false);
  expect(screen.getByText("询价").closest("summary")?.textContent).toContain("普通跟踪");
  fireEvent.click(cards.getByRole("button",{name:"展开剩余 1 项"}));
  fireEvent.click(cards.getByRole("button",{name:/任务 3/}));
  fireEvent.click(cards.getByRole("button",{name:/查看原件 3/}));
  expect(open).toHaveBeenLastCalledWith("c");
  fireEvent.click(cards.getByRole("button",{name:"收起"}));
  expect(cards.getAllByRole("listitem")).toHaveLength(2);
  fireEvent.click(cards.getByRole("button",{name:/交给 Frontdesk .*第 1 项/}));
  expect(ask).toHaveBeenLastCalledWith(expect.objectContaining({source:"a",task:"1"}));
  fireEvent.click(cards.getByRole("button",{name:/查看原件 1/}));
  expect(open).toHaveBeenCalledWith("a");
  fireEvent.click(cards.getByRole("button",{name:/任务 2/}));
  expect(cards.getByText(second.reason)).toBeTruthy();
  fireEvent.click(cards.getByRole("button",{name:/查看原件 2/}));
  expect(open).toHaveBeenLastCalledWith("b");
  expect(cards.getByText("跟进第 2 项")).toBeTruthy();
  fireEvent.click(within(cards.getByRole("list").parentElement!).getByRole("button",{name:/交给 Frontdesk .*第 2 项/}));
  expect(ask).toHaveBeenCalledWith(expect.objectContaining({source:"b",task:"2"}));
  fireEvent.click(screen.getByText("查看周报"));
  expect(screen.queryByRole("region",{name:"优先跟进"})).toBeNull();
  expect(screen.getByRole("heading",{name:"认证申请"})).toBeTruthy();
  expect(screen.getByText("下一步").parentElement?.textContent).toContain("确认签署。");
  expect(screen.getByText("12:30 收到更新。")).toBeTruthy();
  fireEvent.click(screen.getByText("返回今日"));
  expect(screen.getByRole("region",{name:"优先跟进"})).toBeTruthy();
});
