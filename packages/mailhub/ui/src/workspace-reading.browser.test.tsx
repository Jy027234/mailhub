import { page } from "vitest/browser";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { ResumeScreeningWorkspace, type ResumeScreeningClient } from "./resume-screening.js";
import "./styles.css";
import "../standalone-app/app.css";

afterEach(cleanup);

it("keeps long project mail readable across resizable desktop and phone widths", async () => {
  const day = new Intl.DateTimeFormat("sv-SE", {timeZone:"Asia/Shanghai"}).format(new Date());
  const projects = ["DEMO Pack-120 产品验收","Pilot Beta 230 海外服务点审核","备件交付","送修报价","询价跟踪","现场调试","材料采购"];
  const tasks = ["确认授权函由谁签署和发送","核实是否需要重新直交申请材料","安排 QA 流程初审","补齐人员资质和设备证明"];
  const groups = projects.map((name,i)=>({
    id:String(i), name, category:i<2?"认证项目":i<5?"持续业务":"业务线索",
    latest:day, status:i?"初审与取证":"授权与直交", summary:"", detail:"", action:"",
    sources:[{id:"s"+i, date:day.slice(5)+" 10:20", label:"演示", subject:"Sample Customer Review — Operations Handbook Version 3", progress:"核实资格标准及设备证明。".repeat(12)}],
    tasks:tasks.slice(2*i,2*i+2).map((text,j)=>({id:i+"-"+j,source:"s"+i,text,done:false})),
  }));
  const priorities=groups.flatMap(g=>g.tasks.map(t=>({...t,title:g.name})));
  const discovery={title:"演示项目",as_of:day,events:[],groups,priorities,visible:12,business:10,agenda:{
    news:groups.slice(0,6).map(g=>({project:g.name,source:g.sources[0].id,at:day,text:g.status})),
    stalled:projects.slice(-2), meta:{}, week:"认证申请：已收到模板；下一步核对签署人。",at:day+"T16:00",summary:"演示数据",
  }};
  const messages=[
    {id:"1",role:"user",content:"这个授权函是干什么用的？"},
    {id:"2",role:"assistant",content:"该授权函用于授权顾问参与项目的合规工作，协助准备与审核材料。\n**授权顾问协助，申请仍由甲方直接提交。**\n- **谁来签**　由申请方责任经理签署。\n- **谁来交**　顾问协助准备，甲方向审核组提交。\n待核实：是否已签署并发出，尚缺回执。"},
    {id:"3",role:"assistant",content:"## 交付进度\n|事项|进展|负责人|期限|依据|\n|---|---|---|---|---|\n|材质报告|等待内部审核|甲方|本周|[8]|",
      mail_sources:[{origin:"project:discovery",number:8,id:"s1",subject:"材料核查"}]}
  ].map(m=>({...m,created_at:day+"T12:00:00+08:00"}));
  const client={
    getStatus:async()=>({account:{email_address:"demo@example.test",connected:true},gateway:{status:"ready",model:"demo"},folders:[]}),
    listJobs:async()=>({items:[]}), listOutbox:async()=>({items:[]}), getChat:async()=>({messages,view:"projects"}),
    assistant:async()=>({reminders:[],scope:"demo"}), projects:async()=>({projects:[],coverage:{},unassigned:[],discovery,tracking:{scope:"demo",enabled:true,last_sync:day+"T12:00:00+08:00"}})
  } as unknown as ResumeScreeningClient;
  await page.viewport(1487,1058);
  render(<ResumeScreeningWorkspace client={client}/>);
  await screen.findByText("今日工作");
  expect(screen.getAllByText("高优先级").filter(node=>node.checkVisibility())).toHaveLength(2);
  const fits=()=>expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(window.innerWidth);
  fits();
  fireEvent.click(screen.getAllByRole("button",{name:/任务 2 ·/})[0]);
  expect(screen.getByText("跟进第 2 项").checkVisibility()).toBe(true);
  fireEvent.click(screen.getByRole("button",{name:"待办"}));
  expect(screen.getByText("显示 4 / 4 项")).toBeTruthy();
  expect(screen.queryByLabelText("日期 "+tasks[0])).toBeNull();
  fireEvent.click(screen.getByRole("button",{name:"管理待办 · "+tasks[0]}));
  expect(screen.getByLabelText("日期 "+tasks[0]).checkVisibility()).toBe(true);
  fireEvent.click(screen.getByRole("button",{name:"按到期日"}));
  fireEvent.click(screen.getByRole("button",{name:"已逾期"}));
  expect(screen.getByText("显示 0 / 4 项")).toBeTruthy();
  fireEvent.click(screen.getByRole("button",{name:"清除筛选"}));
  await page.viewport(390,844);
  fits();
  fireEvent.click(screen.getByRole("button",{name:"项目汇总"}));
  await page.viewport(390,844);
  fits();
  fireEvent.click(screen.getByRole("button",{name:"收起对话"}));
  expect(screen.queryByRole("heading",{name:"Frontdesk"})).toBeNull();
  expect(screen.getByText("今日工作").getBoundingClientRect().top).toBeLessThan(320);
  fireEvent.click(screen.getByRole("button",{name:"展开对话"}));
  expect(screen.getByRole("heading",{name:"Frontdesk"})).toBeTruthy();
  fireEvent.click(screen.getByRole("button",{name:"日历"}));
  expect(screen.getAllByRole("button",{name:"展开全文"}).length).toBeGreaterThan(0);
  for(const width of [1100,800,390,320]){
    await page.viewport(width,844);
    fits();
    const table=screen.getByRole("region",{name:"分析表格"});
    expect(table.clientWidth).toBeGreaterThan(0);
    expect(table.closest("article")!.scrollWidth).toBeLessThanOrEqual(table.closest("article")!.clientWidth);
    if(width===320) expect(table.scrollWidth).toBeGreaterThan(table.clientWidth);
    const agenda=document.querySelector(".project-calendar aside")!;
    expect(agenda.clientWidth).toBeGreaterThanOrEqual(Math.min(270,width-60));
    expect(agenda.scrollWidth).toBeLessThanOrEqual(agenda.clientWidth);
  }
});
