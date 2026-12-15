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

it("updates attachment coverage, cancels a build and preserves the selected mail", async ()=>{
  let running=false;
  let cancelled=false;
  const request=vi.fn(async (path:string, options?:{body?:unknown})=>{
    if(path==="/mailbox/index/start") running=true;
    if(path==="/mailbox/index/cancel") {running=false;cancelled=true;}
    const query=options?.body as {query?:string;group_by?:string} | undefined;
    return {
      folders:[{ref:"in",name:"收件箱",status:"ready",count:7,reported:9}],
      loading:false, failed:false, total:7, matched:1, page:1, page_size:30,
      items:[{id:"a",folder:"in",subject:"月报",name:"财务",address:"",date:"",match:query?.query?"附件 · 预算.xlsx":""}],
      index:{running,cancelled,done:2,total:6,indexed:running||cancelled?3:1,files:2,partial:1,errors:0}
    };
  });
  render(<MailboxPanel request={request as WorkspaceRequest} selected={["a"]} onSelection={vi.fn()}
    open={vi.fn()} onUnauthorized={vi.fn()}/>);
  const summary = (await screen.findByText("正文索引 1 / 7")).closest("summary")!;
  const details = summary.closest("details")!;
  expect(details.open).toBe(false);
  expect(summary.textContent).toContain("IMAP 差 2 封");
  expect(summary.textContent).toContain("1 个文件提取不全");
  fireEvent.click(summary);
  expect(details.open).toBe(true);
  fireEvent.click(screen.getByText("建立正文和附件索引"));
  fireEvent.click(summary);
  expect(details.open).toBe(false);
  expect(await screen.findByText("建立索引 2 / 6 封")).toBeTruthy();
  expect(details.contains(screen.getByText("取消索引"))).toBe(false);
  fireEvent.click(screen.getByText("取消索引"));
  await screen.findByText(/已取消，已建索引保留/);
  expect(screen.getByText(/正文索引 3 \/ 7 封/)).toBeTruthy();
  expect(screen.getByText(/1 个附件未能完整提取/)).toBeTruthy();
  fireEvent.change(screen.getByRole("searchbox"), {target:{value:"预算"}});
  await screen.findByText("附件 · 预算.xlsx");
  expect((screen.getByLabelText("选择邮件 财务 月报") as HTMLInputElement).checked).toBe(true);
  fireEvent.click(screen.getByText("按会话"));
  await waitFor(()=>expect(request.mock.calls.at(-1)?.[1]?.body).toMatchObject({group_by:"thread",query:"预算"}));
});

function managedPanel(blocked="", status="applied") {
  const request=vi.fn(async (path:string, options?:{body?:unknown})=>{
    if(path.endsWith("/enable")) return {
      grant:"only-selection", folder:"src", blocked, targets:blocked?[]:["dst"], flags:{a:{read:false,star:false}},
    };
    if(path.endsWith("/action")){
      const action=options?.body as {action:string;confirmation?:string};
      return action.action==="move" && !action.confirmation ? {confirmation:"bound"} : {status};
    }
    if(path.endsWith("/disable")) return {disabled:true};
    return {
      folders:["src","dst"].map((ref,i)=>({ref,name:i?"已归档":"合同",status:"ready",count:1,reported:1})),
      loading:false,failed:false,total:1,matched:1,page:1,page_size:30,
      items:[{id:"a",folder:"src",subject:"合同更新",name:"法务",address:"",date:""}],
    };
  });
  const onUnauthorized=vi.fn();
  function Host() {
    const [selected,setSelected]=useState(["a"]);
    return <MailboxPanel request={request as WorkspaceRequest} selected={selected} onSelection={setSelected}
      open={vi.fn()} onUnauthorized={onUnauthorized}/>;
  }
  render(<Host/>);
  return request;
}

async function enableManagement() {
  await screen.findByText("合同更新");
  fireEvent.click(screen.getByText("管理所选"));
  expect(screen.queryByText("加星标")).toBeNull();
  fireEvent.click(screen.getByText("开启邮箱管理"));
  await screen.findByText("加星标");
}

it("starts read-only, enables one explicit flag change and explains protected folders",async()=>{
  const request=managedPanel("protected");
  await enableManagement();
  expect(screen.getByText(/项目跟踪使用的收件箱/)).toBeTruthy();
  expect(screen.queryByText("移动到…")).toBeNull();
  expect(request.mock.calls.some(([path])=>path.endsWith("/action"))).toBe(false);
  expect(request).toHaveBeenCalledWith("/mailbox/management/enable",{method:"POST",body:{ids:["a"],consent:true}});
  fireEvent.click(screen.getByText("加星标"));
  await screen.findByText(/服务器已更新 1 封邮件的星标状态/);
  expect(screen.getByText(/★ 星标/)).toBeTruthy();
  expect(screen.queryByText("加星标")).toBeNull();
  expect(request).toHaveBeenCalledWith("/mailbox/management/action",{method:"POST",body:{grant:"only-selection",action:"star"}});
});

it("requires a bound confirmation to move and clears the old selection after success",async()=>{
  const request=managedPanel();
  await enableManagement();
  fireEvent.change(screen.getByLabelText("移动目标文件夹"),{target:{value:"dst"}});
  fireEvent.click(screen.getByText("移动到…"));
  expect(await screen.findByText(/从「合同」移动到「已归档」/)).toBeTruthy();
  expect(request.mock.calls.filter(([path])=>path.endsWith("/action"))).toHaveLength(1);
  fireEvent.click(screen.getByText("确认移动"));
  await screen.findByText(/已将 1 封邮件移至/);
  expect(request).toHaveBeenCalledWith("/mailbox/management/action",{method:"POST",body:{
    grant:"only-selection",action:"move",destination:"dst",confirmation:"bound",
  }});
  expect(screen.queryByText(/共选/)).toBeNull();
});

it("revokes on deselection and never reports an ambiguous write as successful",async()=>{
  const request=managedPanel("single","unknown");
  await enableManagement();
  fireEvent.click(screen.getByText("清空选择"));
  expect(request).toHaveBeenCalledWith("/mailbox/management/disable",{method:"POST",body:{grant:"only-selection"}});
  fireEvent.click(screen.getByLabelText("选择邮件 法务 合同更新"));
  fireEvent.click(screen.getByText("管理所选"));
  fireEvent.click(screen.getByText("开启邮箱管理"));
  fireEvent.click(await screen.findByText("标为已读"));
  await screen.findByText(/未能确认服务器结果/);
  expect(request.mock.calls.filter(([path])=>path.endsWith("/action"))).toHaveLength(1);
  expect(screen.queryByText(/服务器已更新/)).toBeNull();
});
