import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import {
  ResumeScreeningWorkspace,
  type OutboxRecord,
  type ResumeScreeningChatMessage,
  type ResumeScreeningClient,
  type ResumeScreeningFullMessage,
  type ResumeScreeningJob,
  type ResumeScreeningStatus,
} from "./resume-screening.js";

afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/workspace");
  window.localStorage.clear();
});

const readyStatus: ResumeScreeningStatus = {
  account: { email_address: "recruiting@example.test", connected: true },
  gateway: { status: "ready", model: "screening-model", base_url: "https://ai.example.test/v1" },
  active_job_id: null,
  folders: [
    { name: "INBOX", folder_ref: '"INBOX"' },
    { name: "历史简历", folder_ref: "folder-resumes" },
  ],
};

const result = {
  id: "result-1",
  source: { folder: '"INBOX"', uid: "142", date: "2026-10-21T10:30:00Z", subject: "会计岗位应聘—张女士" },
  name: "张女士",
  residence: "上海浦东新区",
  residence_evidence: "我目前住在上海浦东新区。",
  salary_evidence: "期望月薪 8,000 元。",
  cost_evidence: "负责制造业成本核算和月度成本分析。",
  group: "优先沟通",
  followup: "确认到岗时间。",
  notes: [],
  status: "reviewed" as const,
};

const chatMessages: ResumeScreeningChatMessage[] = [
  { id: "chat-1", role: "user", content: "筛选居住在浦东新区的会计简历", created_at: "2026-10-21T09:00:00Z" },
  { id: "chat-2", role: "assistant", content: "已按要求开始筛选。", created_at: "2026-10-21T09:00:01Z", job_id: "job-1" },
];

const fullMessage: ResumeScreeningFullMessage = {
  subject: "会计岗位应聘—张女士",
  sender: "zhang@example.test",
  to: "recruiting@example.test",
  date: "2026-10-21T10:30:00Z",
  body_text: "您好，我目前住在上海浦东新区。期望月薪 8,000 元。\n曾负责制造业成本核算。\n<img src=x onerror=alert(1)>",
  attachments: [
    { name: "简历.txt", mime: "text/plain", text: "张女士\n成本会计", status: "extracted" },
    { name: "证书扫描件.pdf", mime: "application/pdf", text: "", status: "needs_ocr" },
  ],
  issues: ["needs_ocr", "unknown_parser_code"],
  truncated: false,
};

function makeJob(overrides: Partial<ResumeScreeningJob> = {}): ResumeScreeningJob {
  return {
    id: "job-1",
    status: "completed",
    created_at: "2026-10-21T10:00:00Z",
    criteria: { residence: "上海浦东新区", salary_min: 7000, salary_max: 9000, skill: "成本核算", folders: ['"INBOX"'] },
    progress: { stage: "completed", scanned: 18, total: 18, processed: 18, candidates: 1 },
    coverage: [{ folder: '"INBOX"', reported_total: 18, visible_count: 18, read_count: 18, complete: true, gaps: [] }],
    results: [result],
    error_code: null,
    ...overrides,
  };
}

function makeOutboxRecord(overrides: Partial<OutboxRecord> = {}): OutboxRecord {
  return {
    id: "outbox-1",
    kind: "compose",
    status: "draft",
    revision: 1,
    created_at: "2026-10-21T11:00:00Z",
    updated_at: "2026-10-21T11:00:00Z",
    sender: "recruiting@example.test",
    to: ["candidate@example.test"],
    subject: "面试邀请",
    body_text: "您好，想邀请您参加面试。",
    source_job_id: null,
    source_result_ids: [],
    error_code: null,
    items: [],
    ...overrides,
  };
}

function makeClient(overrides: Partial<ResumeScreeningClient> = {}): ResumeScreeningClient {
  const client: ResumeScreeningClient = {
    createSession: vi.fn(async () => undefined),
    getStatus: vi.fn(async () => readyStatus),
    connectMailbox: vi.fn(async () => ({})),
    configureGateway: vi.fn(async () => ({})),
    checkGateway: vi.fn(async () => ({})),
    listJobs: vi.fn(async () => ({ items: [] })),
    getJob: vi.fn(async () => makeJob()),
    cancelJob: vi.fn(async () => makeJob({ status: "cancelled" })),
    retryJob: vi.fn(async () => makeJob({ id: "job-2", status: "queued" })),
    getChat: vi.fn(async () => ({ messages: [] })),
    sendChat: vi.fn(async () => ({ messages: chatMessages, job: makeJob({ status: "running" }) })),
    listOutbox: vi.fn(async () => ({ items: [] })),
    getOutbox: vi.fn(async (id: string) => makeOutboxRecord({ id })),
    updateOutbox: vi.fn(async (id: string, input: { revision: number; to: string[]; subject: string; body_text: string }) => makeOutboxRecord({ id, revision: input.revision + 1, to: input.to, subject: input.subject, body_text: input.body_text })),
    sendOutbox: vi.fn(async (id: string) => makeOutboxRecord({ id, status: "sending" })),
    getFullMessage: vi.fn(async () => fullMessage),
  };
  return { ...client, ...overrides };
}

describe("ResumeScreeningWorkspace", () => {
  it("opens the matching original from a citation in saved chat while its sources are collapsed", async () => {
    const client = makeClient({getChat: async () => ({messages: [{
      id: "answer", role: "assistant", created_at: "2026-12-17", content: "已核对 [8]，其余待查 [1]。",
      mail_sources: [{number: 8, origin: "job-1", id: "result-1", subject: "验收邮件"}],
    }]})});
    render(<ResumeScreeningWorkspace client={client} />);
    const citation = await screen.findByText("[8]");
    expect(citation.getAttribute("aria-label")).toBe("查看原件 8 · 验收邮件");
    expect(screen.getByText("查看 1 封原件").closest("details")?.open).toBe(false);
    fireEvent.click(citation);
    await screen.findByRole("heading", {name: fullMessage.subject});
    expect(client.getFullMessage).toHaveBeenCalledWith("job-1", "result-1");
  });

  it("focuses an open message over the checked set, preserving both the reader and the selection", async () => {
    const page = {
      folders:[{ref:"in", name:"收件箱", count:2, reported:2, status:"ready"}],
      items:["one","two"].map(id=>({id,folder:"in",name:"访客",address:"a@example.test",subject:id,date:""})),
      loading:false, failed:false, total:2, matched:2, page:1, page_size:30, groups:[],
    };
    const sendChat = vi.fn(async()=>({messages:[{id:"analysis",role:"assistant" as const,created_at:"2026-01-02",content:"本次核实完毕"}],
      frontdesk:"selected_mail",view:"mailbox" as const,job:null}));
    const client = makeClient({workspace: (async () => page) as NonNullable<ResumeScreeningClient["workspace"]>,sendChat});
    render(<ResumeScreeningWorkspace client={client}/>);
    fireEvent.click(await screen.findByRole("button",{name:"邮件"}));
    fireEvent.click(await screen.findByLabelText("选择邮件 访客 one"));
    fireEvent.click(screen.getByLabelText("选择邮件 访客 two"));
    expect(screen.getByText("已选 2 封邮件")).toBeTruthy();
    fireEvent.click(screen.getByRole("button",{name:/访客 two/}));
    await screen.findByRole("region",{name:"完整邮件视图"});
    const input=screen.getByRole("textbox",{name:"消息"}) as HTMLTextAreaElement;
    fireEvent.change(input,{target:{value:"后面再问"}});
    fireEvent.click(screen.getByRole("button",{name:"总结邮件"}));
    await screen.findByText("本次核实完毕");
    expect(input.value).toBe("后面再问");
    expect(sendChat).toHaveBeenCalledWith(expect.objectContaining({context:{view:"mailbox",mail:{origin:"mailbox",ids:["two"],action:"summary",request_id:expect.stringMatching(/^[0-9a-f]{32}$/)}}}));
    fireEvent.click(screen.getByRole("button",{name:"返回邮件列表"}));
    await screen.findByText("已选 2 封邮件");
    fireEvent.change(screen.getByRole("textbox",{name:/消息/}),{target:{value:"请对比"}})
    fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
    await waitFor(()=>expect(sendChat).toHaveBeenLastCalledWith({message:"请对比",context:{view:"mailbox",mail:{origin:"mailbox",ids:["one","two"],request_id:expect.any(String)}}}));
  });

  it("browses all folders without AI, then returns to the selected folder from the original", async () => {
    const list = {
      folders:[{ref:"in",name:"收件箱",count:1,reported:3,status:"partial"}],
      items:[{id:"readable",folder:"in",name:"访客",address:"a@example.test",subject:"核对费用",date:""}],
      loading:false, failed:false, total:1, matched:1, page:1, page_size:30,
    };
    const workspace = vi.fn(async () => list);
    const client = makeClient({
      workspace: workspace as NonNullable<ResumeScreeningClient["workspace"]>,
      getStatus: async () => ({...readyStatus,gateway:{status:"unconfigured"}}),
    });
    render(<ResumeScreeningWorkspace client={client}/>);
    fireEvent.click(await screen.findByRole("button",{name:"邮件"}));
    expect(await screen.findByText(/可见 1 封.*服务器报告 3 封/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("邮件文件夹"),{target:{value:"in"}});
    await waitFor(()=>expect(workspace).toHaveBeenCalledWith("/mailbox/list",expect.objectContaining({body:expect.objectContaining({folder:"in"})})));
    fireEvent.click(screen.getByRole("button",{name:/核对费用/}));
    await screen.findByRole("region",{name:"完整邮件视图"});
    expect(client.getFullMessage).toHaveBeenCalledWith("mailbox","readable");
    for (const link of screen.getAllByText("下载原始邮件 (.eml)")) expect(link.getAttribute("href")).toBe("/api/workspace/mailbox/messages/readable/raw");
    fireEvent.click(screen.getByRole("button",{name:"返回邮件列表"}));
    expect((await screen.findByRole("combobox",{name:"邮件文件夹"}) as HTMLSelectElement).value).toBe("in");
    fireEvent.click(screen.getByRole("button",{name:"草稿与发送记录"}));
    expect(screen.queryByText("核对费用")).toBeNull();
    expect(client.sendChat).not.toHaveBeenCalled();
  });

  it("sends read-only organization instructions and returns from the original with its group selected", async () => {
    const item={id:"source1",date:"2026-12-14T08:00:00+08:00",subject:"核对报价",sender:"供应商",folder:"收件",
      group:"待回复",quote:"请确认金额",partial:false,summary:"等待确认报价。"};
    const organize:NonNullable<ResumeScreeningClient["organize"]>=async ()=>({
      id:"sort1",model:"local",request:"整理本周邮件",created_at:item.date,status:"completed",error:null,
      plan:{scope:"inbox",start:null,end:null,limit:null,groups:["待回复","通知"],criteria:"本周"},
      summary:"关注报价与到期日。",items:[item,{...item,id:"source2",subject:"收件通知",group:"通知"}],
      total:2,analyzed:2,failed:0,partial:0,protected:0,undated:0,coverage:[],
    });
    const client=makeClient({organize,sendChat:vi.fn(async()=>({messages:[{
      id:"reply",role:"assistant" as const,content:"已开始整理",created_at:item.date,organize_id:"sort1"
    }],view:"organize" as const,organize_id:"sort1",job:null}))});
    render(<ResumeScreeningWorkspace client={client}/>);
    fireEvent.click(await screen.findByRole("button",{name:"更多"}));
    fireEvent.click(screen.getByRole("button",{name:"快速整理"}));
    fireEvent.change(screen.getByRole("textbox",{name:/消息/}),{target:{value:"整理本周邮件"}});
    fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
    expect(await screen.findByText("关注报价与到期日。")).toBeTruthy();
    expect(client.sendChat).toHaveBeenCalledWith({message:"整理本周邮件",context:{mode:"organize"}});
    fireEvent.click(screen.getByRole("button",{name:/待回复 1/}));
    expect(screen.queryByText("收件通知")).toBeNull();
    fireEvent.click(screen.getByRole("button",{name:/查看原始邮件/}));
    await screen.findByRole("region",{name:"完整邮件视图"});
    expect(client.getFullMessage).toHaveBeenCalledWith("organize:sort1","source1");
    expect(screen.getAllByText("下载原始邮件 (.eml)")[0].getAttribute("href")).toBe("/api/workspace/organize/sort1/messages/source1/raw");
    fireEvent.click(screen.getByRole("button",{name:"返回整理结果"}));
    await screen.findByRole("heading",{name:"核对报价"});
    expect(screen.queryByText("收件通知")).toBeNull();
    expect(client.sendOutbox).not.toHaveBeenCalled();
  });

  it("allows chat after restart with a configured model and no recent health probe", async () => {
    const client=makeClient({getStatus: async()=>({...readyStatus,gateway:{status:"unknown",model:"configured"}})});
    render(<ResumeScreeningWorkspace client={client}/>);
    await screen.findByRole("heading",{name:"Frontdesk"});
    expect(screen.queryByText(/请先配置 AI 服务/)).toBeNull();
    fireEvent.change(screen.getByRole("textbox",{name:/消息/}),{target:{value:"查邮件"}});
    expect((screen.getByRole("button",{name:"发送消息"}) as HTMLButtonElement).disabled).toBe(false);
    expect(client.checkGateway).not.toHaveBeenCalled();
  });

  it("keeps one Frontdesk entry and the current view even with legacy conversation flags", async () => {
    const thread={id:"thread-a",count:2,hidden:0,title:"历史",view:"screening" as const,pinned:false,archived:false,updated_at:chatMessages[1].created_at,trial_available:true,native_trial:true};
    const manageChat=vi.fn<NonNullable<ResumeScreeningClient["manageChat"]>>(async()=>({messages:[],conversation:{...thread,id:"thread-b",count:0},view:thread.view}));
    const client=makeClient({getChat:async()=>({conversation:thread,messages:chatMessages,view:thread.view}),manageChat,history:async()=>({items:[thread]})});
    render(<ResumeScreeningWorkspace client={client}/>);
    await screen.findByRole("heading",{name:"Frontdesk"});
    expect(screen.queryByText(/试用/)).toBeNull();
    fireEvent.click(await screen.findByRole("button",{name:"历史对话"}));
    await screen.findByText("历史");
    expect(screen.queryByRole("button",{name:/新建|新对话/})).toBeNull();
    fireEvent.click(screen.getByRole("button",{name:"返回对话"}));
    fireEvent.click(screen.getByRole("button",{name:"新对话"}));
    await screen.findByText("你想找什么样的人选？");
    expect(manageChat.mock.calls).toEqual([[{current:"thread-a",action:"new",view:"screening",keep_empty:false}]]);
    expect(client.sendChat).not.toHaveBeenCalled();
  });
  it("clears the screen without dropping context, restores history and separates unsent drafts", async () => {
    const thread={id:"thread-a",count:2,hidden:0,title:"会计筛选",view:"screening" as const,pinned:false,archived:false,updated_at:chatMessages[1].created_at};
    const original={conversation:thread,messages:chatMessages,view:thread.view};
    const other={conversation:{...thread,id:"thread-b",count:0,title:"新对话"},messages:[],view:thread.view};
    const manageChat=vi.fn<NonNullable<ResumeScreeningClient["manageChat"]>>(async input=>{
      if(input.action==="clear") return {...original,messages:[],conversation:{...thread,hidden:2}};
      return input.action==="new" ? other : original;
    });
    const history=vi.fn(async()=>({items:[thread]}));
    const client=makeClient({getChat:async()=>original,manageChat,history});
    render(<ResumeScreeningWorkspace client={client}/>);
    await screen.findByText(chatMessages[1].content);
    fireEvent.click(screen.getByRole("button",{name:"清屏"}));
    fireEvent.click(await screen.findByRole("button",{name:"显示之前的 2 条消息"}));
    await screen.findByText(chatMessages[1].content);
    fireEvent.change(screen.getByRole("textbox",{name:"消息"}),{target:{value:"继续核对"}});
    fireEvent.click(screen.getByRole("button",{name:"新对话"}));
    await screen.findByText("你想找什么样的人选？");
    expect((screen.getByRole("textbox",{name:"消息"}) as HTMLTextAreaElement).value).toBe("");
    fireEvent.click(screen.getByRole("button",{name:"历史对话"}));
    fireEvent.click(await screen.findByText("会计筛选"));
    await screen.findByText(chatMessages[1].content);
    expect((screen.getByRole("textbox",{name:"消息"}) as HTMLTextAreaElement).value).toBe("继续核对");
    expect(manageChat.mock.calls.map(([c])=>c.action)).toEqual(["clear","reveal","new","open"]);
    expect(client.sendChat).not.toHaveBeenCalled();
    expect(client.sendOutbox).not.toHaveBeenCalled();
  });
  it("opens the calendar from tracking and saves a local event for a selected date", async () => {
    window.history.replaceState(null, "", "/workspace/?report=projects&tab=calendar");
    const sent:unknown[] = [];
    const day = new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Shanghai"}).format(new Date());
    const client = makeClient({
      getChat: async () => ({messages:[],view:"screening"}),
      projects: async <T,>(path:string,options?:{body?:unknown})=>{
        if (options) sent.push([path,options.body]);
        return {projects:[],selected:null,account:null,unassigned:[],coverage:{},
          tracking:{scope:"1234567890abcdef",enabled:true,interval:5,folders:["收件"]},
          discovery:{title:"汇总",as_of:day,events:[],priorities:[],
            groups:[{name:"交接",latest:day,tasks:[{id:"123",text:"核实交期",due:day,estimated:true,done:false}],
              sources:[{id:"3",date:day.slice(5)+" 09:00",at:day+"T09:00:00+08:00",label:"来信"}]}]}} as T;
      },
    });
    render(<ResumeScreeningWorkspace client={client}/>);
    await screen.findByRole("region",{name:"项目日历"});
    expect(screen.getByText("预计到期")).toBeTruthy();
    expect(screen.getByRole("button",{name:day+" 1 项待办，1 封邮件"})).toBeTruthy();
    fireEvent.click(screen.getByRole("button",{name:"上个月"}));
    fireEvent.click(screen.getByRole("button",{name:"今天"}));
    fireEvent.click(screen.getByRole("button",{name:/新建日程/}));
    fireEvent.change(screen.getByLabelText("日程名称"),{target:{value:"确认交接"}});
    fireEvent.click(screen.getByRole("button",{name:"保存"}));
    await waitFor(()=>expect(sent).toEqual([["/discovery/event",{scope:"1234567890abcdef",day,clock:"",title:"确认交接",remove:false}]]));
    expect(client.sendOutbox).not.toHaveBeenCalled();
  });

  it("refreshes project priority and reminders in place and resets only the project override", async () => {
    let pinned=false;
    const assistant=vi.fn(async (body?:Record<string,unknown>)=>{
      if(body?.action==="reset_project_rank") pinned=false;
      return {version:pinned?2:1,scope:"user",tracking_scope:"tracking",engine:"",account:"a",paused:false,
        temporary:false,muted:false,auto:false,items:[],references:[],projects:[],
        reminders:pinned?[{id:"r",task:"b",group:"g",project:"验收",text:"签收",role:"",due:null,
          estimated:false,source:"s",dismissed:false}]:[]};
    });
    const client=makeClient({
      assistant,
      getChat:async()=>({messages:[],view:"projects",project_tab:"summary"}),
      sendChat:async()=>{
        pinned=true;
        return {messages:chatMessages,job:null,view:"projects",frontdesk:"project_priority"};
      },
      projects:async <T,>()=>({account:null,projects:[],coverage:{},unassigned:[],discovery:{
        title:"跟踪",as_of:"2026-12-14",priorities:pinned?[{title:"验收",source:"s",text:"签收",id:"b"}]:[],
        agenda:{news:[],stalled:[],paused:false,meta:{
          a:{rank:2,high:pinned,reason:"复核"},b:{rank:pinned?1:3,high:pinned,reason:pinned?"项目置顶":"自动"},
        }},
        groups:[{id:"g",name:"验收",category:"交付",priority_mark:pinned?"pin":null,latest:"2026-12-14",
          sources:[{id:"s",date:"12-14",label:"原件"}],tasks:[{id:"a",text:"核对",source:"s"},{id:"b",text:"签收",source:"s"}]}],
      }} as T),
    });
    render(<ResumeScreeningWorkspace client={client}/>);
    await screen.findByText("验收");
    fireEvent.change(screen.getByRole("textbox",{name:"消息"}),{target:{value:"验收项目置顶"}});
    fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
    await screen.findByRole("button",{name:/高优先级.*验收/});
    await screen.findByRole("button",{name:"我的助理 1 条提醒"});
    fireEvent.click(screen.getByRole("button",{name:"待办"}));
    fireEvent.click(screen.getByRole("button",{name:"只看高优先级"}));
    expect(screen.getAllByRole("button",{name:/管理待办/}).map(el=>el.getAttribute("aria-label")))
      .toEqual(["管理待办 · 签收","管理待办 · 核对"]);
    fireEvent.click(screen.getByRole("button",{name:"项目汇总"}));
    fireEvent.click(screen.getByText("验收"));
    fireEvent.click(screen.getByRole("button",{name:"恢复项目自动排序"}));
    expect(assistant).toHaveBeenCalledWith({action:"reset_project_rank",project:"g",scope:"user",version:2});
    await waitFor(()=>expect(screen.queryByText("项目已置顶")).toBeNull());
  });

  it("marks only the selected project and open action across summary, tasks and calendar", async () => {
    window.history.replaceState(null, "", "/workspace/?report=projects");
    const day = new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Shanghai"}).format(new Date());
    const client = makeClient({
      getChat: async () => ({messages:[],view:"projects"}),
      projects: async <T,>() => ({account:null,projects:[],coverage:{},unassigned:[],discovery:{
        title:"跟踪",as_of:day,events:[],priorities:[{title:"设备验收",source:"s1",text:"检查设备"}],
        groups:["设备验收","发票核对"].map((name,i)=>({
          name,category:"交付",latest:day,sources:[{id:"s"+(i+1),date:"12-14 10:00",label:"原件"}],
          tasks:[{id:String(i),text:"检查设备",source:"s"+(i+1),done:false,due:day}],
        })),
      }} as T),
    });
    render(<ResumeScreeningWorkspace client={client}/>);
    const label = await screen.findByRole("button",{name:/高优先级.*设备验收/});
    expect(label).toBeTruthy();
    expect(screen.getByText("发票核对").closest("summary")?.textContent).not.toContain("高优先级");
    expect(screen.getAllByText("高优先级").some(el=>el.closest("summary"))).toBe(true);
    fireEvent.click(screen.getByRole("button",{name:"待办"}));
    expect(screen.getAllByText("高优先级")).toHaveLength(1);
    fireEvent.click(screen.getByRole("button",{name:"日历"}));
    expect(screen.getByRole("button",{name:day+" 高优先级，2 项待办"})).toBeTruthy();
    expect(screen.getAllByText("高优先级")).toHaveLength(1);
  });

  it("opens an inbox report over the saved chat view and reads its linked message", async () => {
    window.history.replaceState(null, "", "/workspace/?report=projects");
    const client = makeClient({
      getChat: async () => ({messages: [], view: "outbox"}),
      projects: async <T,>(path: string) => {
        if (path === "/discovery/sources/3") return fullMessage as T;
        return {account: null, projects: [], coverage: {}, unassigned: [], discovery: {
          title: "设备项目汇总", as_of: "2026-12-14", markdown: "报告", priorities: [],
          groups: [{name: "设备验收", category: "交付", latest: "2026-12-14",
            sources: [{date: "12-14 10:00", id: "3", label: "验收清单"}]}],
        }} as T;
      },
    });
    render(<ResumeScreeningWorkspace client={client} />);
    fireEvent.click(await screen.findByText("设备验收"));
    fireEvent.click(screen.getByRole("button", {name: /验收清单/}));
    await screen.findByRole("heading", {name: fullMessage.subject});
    expect(client.getFullMessage).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", {name: "返回项目汇总"}));
    await screen.findByRole("button", {name: /验收清单/});
    expect(window.location.search).toBe("?report=projects");
  });

  it("opens a project report and requests versioned approval without using a personal mailbox", async () => {
    const entry = {
      id: "advice", topic: "设备验收", kind: "risk", quote: "预计延至22日", summary: "供应商建议延期",
      subject: "P-17", sender: "supplier@example.org", source: "17", expected_revision: "plan1",
    };
    const calls: unknown[] = [];
    const client = makeClient({
      getStatus: async () => ({ ...readyStatus, account: {connected: false, email_address: null} }),
      getChat: async () => ({messages: [], view: "projects"}),
      projects: async <T,>(path: string, options?: {body?: unknown}) => {
        if (options) calls.push([path,options.body]);
        return {
          account: {email_address: "projects@example.org",connected: true},
          selected:"P-17",projects:[{code:"P-17",name:"设备交付"}],coverage:{counts:{}},unassigned:[],
          report:{period:"week",date:"2026-12-14",text:"尚无确认变更",items:[],changes:[],history:[],
            pending: calls.length ? [] : [entry]},
        } as T;
      },
    });
    render(<ResumeScreeningWorkspace client={client} />);
    const approval = await screen.findByRole("button", { name: "记录风险" });
    expect(screen.getByText("预计延至22日")).toBeTruthy();
    fireEvent.click(approval);
    await screen.findByText("已确认，跟踪清单和报告已更新。");
    expect(calls).toEqual([["/P-17/review",{id:"advice",approve:true,expected_revision:"plan1"}]]);
    expect(client.sendOutbox).not.toHaveBeenCalled();
  });

  it("exchanges the one-time launcher token after removing it from the address bar", async () => {
    const token = "one-time-launch-token-1234567890";
    window.history.replaceState(null, "", "/workspace/#login=" + encodeURIComponent(token));
    let fragmentAtExchange = "not-checked";
    const client = makeClient({ createSession: vi.fn(async () => { fragmentAtExchange = window.location.hash; }) });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByRole("heading", { name: "Frontdesk" });
    expect(client.createSession).toHaveBeenCalledWith(token);
    expect(fragmentAtExchange).toBe("");
    expect(window.location.hash).toBe("");
  });

  it("starts screening from a natural-language request and presents progress with evidence", async () => {
    const created = makeJob({
      status: "running",
      progress: { stage: "scanning", scanned: 4, total: 18, processed: 2, candidates: 1 },
    });
    const client = makeClient({
      sendChat: vi.fn(async () => ({ messages: chatMessages, job: created })),
    });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByText("结果会显示在这里");
    expect(screen.queryByLabelText("期望居住区域")).toBeNull();
    expect(screen.queryByLabelText("月薪最低金额")).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "消息" }), { target: { value: "筛选居住在浦东新区，月薪7000–9000元，有成本核算经验的会计简历" } });
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));

    expect(await screen.findByRole("heading", { name: "正在筛选简历" })).toBeTruthy();
    expect(await screen.findByText("负责制造业成本核算和月度成本分析。")).toBeTruthy();
    expect(client.sendChat).toHaveBeenCalledWith({ message: "筛选居住在浦东新区，月薪7000–9000元，有成本核算经验的会计简历" });
  });

  it("shows assistant clarification when a chat response has no job", async () => {
    const messages: ResumeScreeningChatMessage[] = [
      { id: "user-1", role: "user", content: "帮我找会计", created_at: "2026-10-21T09:00:00Z" },
      { id: "assistant-1", role: "assistant", content: "请补充月薪范围和居住区域。", created_at: "2026-10-21T09:00:01Z" },
    ];
    const client = makeClient({ sendChat: vi.fn(async () => ({ messages, job: null })) });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByRole("heading", { name: "Frontdesk" });
    fireEvent.change(screen.getByRole("textbox", { name: "消息" }), { target: { value: "帮我找会计" } });
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));

    expect(await screen.findByText("请补充月薪范围和居住区域。")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "筛选已完成" })).toBeNull();
  });

  it("shows the empty results state after a completed scan with no candidates", async () => {
    const job = makeJob({ results: [], progress: { stage: "completed", scanned: 5, total: 5, processed: 5, candidates: 0 } });
    const client = makeClient({ listJobs: vi.fn(async () => ({ items: [job] })), getJob: vi.fn(async () => job) });
    render(<ResumeScreeningWorkspace client={client} />);

    expect(await screen.findByText("这次没有识别到简历邮件")).toBeTruthy();
    expect(screen.getByText("可以在对话中补充或调整筛选条件，再发送新的请求。")).toBeTruthy();
  });

  it("keeps priority groups first and describes analysis failures accurately", async () => {
    const businessMail = { ...result, id: "business-1", name: "业务邮件", group: "其他邮件" };
    const failedRead = {
      ...result,
      id: "failed-read-1",
      name: "",
      residence: "",
      residence_evidence: undefined,
      salary_evidence: "",
      cost_evidence: "",
      group: "读取或分析待重试",
      status: "error" as const,
    };
    const job = makeJob({ results: [businessMail, failedRead, result] });
    const client = makeClient({ listJobs: vi.fn(async () => ({ items: [job] })), getJob: vi.fn(async () => job) });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByRole("heading", { name: "筛选已完成" });
    const names = document.querySelectorAll(".resume-screening__candidate h3");
    expect(Array.from(names).map((heading) => heading.textContent)).toEqual(["张女士", "业务邮件", "未识别姓名"]);
    expect(screen.getAllByText("我目前住在上海浦东新区。")).toHaveLength(2);
    expect(screen.getByText("尚未完成分析")).toBeTruthy();
    expect(screen.queryByText("邮件中未识别到现居区域信息")).toBeNull();
    fireEvent.click(screen.getByText("查看邮件扫描范围"));
    expect(screen.getByText("当前可见邮件已覆盖")).toBeTruthy();
  });

  it("pages large result sets after filtering and finds matches beyond the first page", async () => {
    const job = makeJob({
      results: Array.from({length:42}, (_, i) => ({...result,id:String(i),name:"候选人" + (i+1)})),
    });
    const client = makeClient({ listJobs: vi.fn(async () => ({items:[job]})), getJob: vi.fn(async () => job) });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByText("候选人1");
    expect(screen.queryByText("候选人21")).toBeNull();
    fireEvent.click(screen.getAllByText("下一页")[0]);
    expect(screen.getByText("候选人21")).toBeTruthy();
    fireEvent.change(screen.getAllByLabelText("跳至结果页")[0],{target:{value:"3"}});
    expect(screen.getByText("候选人42")).toBeTruthy();
    const search = screen.getByRole("searchbox", {name:"搜索结果"});
    fireEvent.change(search,{target:{value:"候选人2"}});
    expect(screen.getByText("候选人2")).toBeTruthy();
    expect(screen.queryByText("下一页")).toBeNull();
    fireEvent.change(search,{target:{value:""}});
    expect(screen.getByText("候选人1")).toBeTruthy();
    fireEvent.change(search,{target:{value:"候选人42"}});
    expect(screen.getByText("候选人42")).toBeTruthy();
  });

  it("explains mailbox coverage gaps", async () => {
    const job = makeJob({
      status: "partial",
      coverage: [{ folder: "folder-resumes", reported_total: 29, visible_count: 18, read_count: 17, complete: false, gaps: ["provider_limit"] }],
    });
    const client = makeClient({ listJobs: vi.fn(async () => ({ items: [job] })), getJob: vi.fn(async () => job) });
    render(<ResumeScreeningWorkspace client={client} />);

    expect(await screen.findByRole("heading", { name: "邮件覆盖不完整，结果可能不包含全部简历" })).toBeTruthy();
    expect(screen.getByText("历史简历：已发现 18 / 29 封，已读取 17 封")).toBeTruthy();
    expect(screen.getByText("以上判断来自邮件中列出的信息；请结合原始邮件人工复核。")).toBeTruthy();
  });

  it("opens full mail beside the conversation and preserves filters when returning", async () => {
    const otherResult = { ...result, id: "result-2", name: "李女士", group: "其他邮件" };
    const job = makeJob({ results: [result, otherResult] });
    const client = makeClient({
      listJobs: vi.fn(async () => ({ items: [job] })),
      getJob: vi.fn(async () => job),
      getFullMessage: vi.fn(async () => fullMessage),
    });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByRole("heading", { name: "筛选已完成" });
    const search = screen.getByRole("searchbox", { name: "搜索结果" });
    fireEvent.change(search, { target: { value: "张" } });
    const group = screen.getByLabelText("结果分组");
    fireEvent.change(group, { target: { value: "优先沟通" } });
    fireEvent.click(screen.getByText("查看原始邮件依据"));
    fireEvent.click(screen.getByRole("button", { name: "查看完整邮件" }));

    expect(await screen.findByRole("heading", { name: "会计岗位应聘—张女士" })).toBeTruthy();
    expect(window.location.search).toContain("email_job=job-1");
    expect(screen.getByText(/曾负责制造业成本核算/)).toBeTruthy();
    expect(screen.getByText(/张女士\s+成本会计/)).toBeTruthy();
    expect(screen.getByText("扫描件或图片，未提取文字")).toBeTruthy();
    expect(screen.getByText("PDF 文档")).toBeTruthy();
    expect(screen.getByText("部分内容未能转换为文字，可下载原始邮件核对")).toBeTruthy();
    expect(screen.queryByText("needs_ocr")).toBeNull();
    expect(screen.queryByRole("img")).toBeNull();
    const rawLinks = screen.getAllByRole("link", { name: "下载原始邮件 (.eml)" });
    const rawLink = rawLinks[0];
    expect(rawLink.getAttribute("href")).toBe("/api/workspace/jobs/job-1/messages/result-1/raw");
    expect(rawLink.getAttribute("download")).toBe("mailhub-message.eml");
    expect(client.getFullMessage).toHaveBeenCalledWith("job-1", "result-1");
    expect(screen.getByRole("heading", { name: "Frontdesk" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "完整邮件视图" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "展开阅读" }));
    expect(screen.getByRole("main").classList.contains("is-reading-expanded")).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "恢复双栏" }));
    expect(screen.getByRole("main").classList.contains("is-reading-expanded")).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "返回工作台" }));
    expect(await screen.findByRole("heading", { name: "筛选已完成" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "张女士" })).toBeTruthy();
    expect((screen.getByRole("searchbox", { name: "搜索结果" }) as HTMLInputElement).value).toBe("张");
    expect((screen.getByLabelText("结果分组") as HTMLSelectElement).value).toBe("优先沟通");
    expect(screen.queryByRole("heading", { name: "李女士" })).toBeNull();
  });

  it("shows loading, failure recovery, and retry in the full-mail view", async () => {
    const job = makeJob();
    const getFullMessage = vi.fn()
      .mockRejectedValueOnce(new Error("message unavailable"))
      .mockResolvedValueOnce(fullMessage);
    const client = makeClient({ listJobs: vi.fn(async () => ({ items: [job] })), getJob: vi.fn(async () => job), getFullMessage });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByRole("heading", { name: "筛选已完成" });
    fireEvent.click(screen.getByText("查看原始邮件依据"));
    fireEvent.click(screen.getByRole("button", { name: "查看完整邮件" }));
    expect(await screen.findByRole("heading", { name: "无法读取完整邮件" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "下载原始邮件" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "重试读取" }));
    expect(await screen.findByRole("heading", { name: "会计岗位应聘—张女士" })).toBeTruthy();
    expect(getFullMessage).toHaveBeenCalledTimes(2);
  });

  it("opens setup guidance from an empty mailbox without requesting credentials in chat", async () => {
    const client = makeClient({
      getStatus: async () => ({ ...readyStatus, account: {connected: false, email_address: null}, gateway: {status: "unconfigured"} }),
      workspace: async <T,>() => ({profiles: []} as T),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    fireEvent.click(await screen.findByRole("button", { name: "邮件" }));
    expect(screen.getByText(/无需先配置 AI 服务/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "连接邮箱后浏览邮件" }));
    const guide = screen.getByText(/如何获取授权码/);
    fireEvent.click(guide);
    expect(guide.closest("details")?.open).toBe(true);
    expect(screen.getByText(/开启 IMAP（收件）和 SMTP（发件）/)).toBeTruthy();
    expect(screen.getByText(/客户端收取范围/)).toBeTruthy();
    expect(screen.getByText(/应用专用密码/)).toBeTruthy();
    expect(screen.getByText(/不要把密码或授权码发到对话里/)).toBeTruthy();
    expect(screen.queryByRole("button", {name:"仅验证连接"})).toBeNull();
    expect(client.connectMailbox).not.toHaveBeenCalled();
    expect(client.sendChat).not.toHaveBeenCalled();
  });

  it("keeps reading instructions available without opening the replacement form", async () => {
    const client = makeClient({
      workspace: async <T,>() => ({profiles: []} as T),
      getStatus: async () => ({ ...readyStatus, gateway: {status: "unconfigured"} }),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    fireEvent.click(await screen.findByRole("button", { name: "设置" }));
    expect(screen.getByText(/全部邮件.*查看原文/)).toBeTruthy();
    expect(screen.getByText(/使用对话前.*配置 AI 服务/)).toBeTruthy();
    expect(screen.getByText(/总结邮件.*截止日期/)).toBeTruthy();
    fireEvent.click(screen.getByText(/如何获取授权码/));
    expect(screen.getByText("更换邮箱连接").closest("details")?.open).toBe(false);
    expect(client.connectMailbox).not.toHaveBeenCalled();
  });

  it("shows a setup dialog instead of persistent connection and criteria forms", async () => {
    const client = makeClient();
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByRole("heading", { name: "Frontdesk" });

    expect(screen.queryByLabelText("邮箱地址")).toBeNull();
    expect(screen.queryByLabelText("服务地址")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    expect(screen.getByRole("dialog", { name: "工作台设置" })).toBeTruthy();
    expect(screen.getByText(/从“更多”打开“简历筛选”/)).toBeTruthy();
    expect(screen.getByLabelText("邮箱地址")).toBeTruthy();
    expect(screen.getByLabelText("服务地址")).toBeTruthy();
    expect(screen.queryByLabelText("期望居住区域")).toBeNull();
  });

  it("checks custom SSL endpoints without saving or reusing credentials after a server change", async () => {
    const client = makeClient({checkMailbox:vi.fn(async()=>({
      imap:{ok:true as const,visible:4,reported:19},smtp:{ok:true},
    }))});
    render(<ResumeScreeningWorkspace client={client}/>);
    fireEvent.click(await screen.findByRole("button",{name:"设置"}));
    fireEvent.click(screen.getByText("更换邮箱连接"));
    fireEvent.click(screen.getByRole("button",{name:"自定义邮件服务器"}));
    const change = (label:string,value:string) => fireEvent.change(screen.getByLabelText(label),{target:{value}});
    change("IMAP 服务器","imap.custom.test");
    change("IMAP 端口","1993");
    change("SMTP 服务器","smtp.custom.test");
    change("SMTP 端口","1465");
    change("IMAP 客户端授权码","check-only");
    fireEvent.click(screen.getByRole("button",{name:"仅验证连接"}));
    await screen.findByText(/当前可见 4 封，服务器报告 19 封/);
    expect(screen.getByText(/收件箱历史范围不完整/)).toBeTruthy();
    expect(screen.getByText(/确认收取范围后，重新输入授权码/)).toBeTruthy();
    expect(screen.getByText(/SMTP 登录成功。.*未发送邮件/)).toBeTruthy();
    expect(client.checkMailbox).toHaveBeenCalledWith({email_address:readyStatus.account.email_address,
      authorization_code:"check-only",imap_host:"imap.custom.test",imap_port:1993,smtp_host:"smtp.custom.test",smtp_port:1465});
    const password = screen.getByLabelText("IMAP 客户端授权码") as HTMLInputElement;
    expect(password.value).toBe("");
    change("IMAP 客户端授权码","new-code");
    change("SMTP 服务器","changed.custom.test");
    expect(password.value).toBe("");
    expect(screen.queryByText(/SMTP 登录成功/)).toBeNull();
    fireEvent.click(screen.getByRole("button",{name:"保存邮箱连接"}));
    expect(client.connectMailbox).not.toHaveBeenCalled();
  });

  it("discards the previous mailbox's job, chat draft and late message response on switch", async () => {
    let finishReading!: (message: ResumeScreeningFullMessage) => void;
    const pending = new Promise<ResumeScreeningFullMessage>(resolve => { finishReading = resolve; });
    const client = makeClient({ getFullMessage: vi.fn(() => pending) });
    vi.mocked(client.listJobs).mockResolvedValueOnce({ items: [makeJob()] });
    vi.mocked(client.getChat).mockResolvedValueOnce({ messages: chatMessages });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByRole("heading", { name: "筛选已完成" });
    fireEvent.change(screen.getByRole("textbox", { name: "消息" }), { target: { value: "旧邮箱未发送内容" } });
    fireEvent.click(screen.getByText("查看原始邮件依据"));
    fireEvent.click(screen.getByRole("button", { name: "查看完整邮件" }));
    expect(client.getFullMessage).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "设置" }));
    fireEvent.click(screen.getByText("更换邮箱连接"));
    const account = { connected: true, email_address: "new@example.test" };
    vi.mocked(client.getStatus).mockResolvedValue({ ...readyStatus, account });
    fireEvent.change(screen.getByLabelText("邮箱地址"), { target: { value: account.email_address } });
    fireEvent.change(screen.getByLabelText("IMAP 客户端授权码"), { target: { value: "test-code" } });
    fireEvent.click(screen.getByRole("button", { name: "保存邮箱连接" }));
    await screen.findByText("邮箱连接已更新。");
    fireEvent.click(screen.getByRole("button", { name: "关闭设置" }));
    await act(async () => { finishReading(fullMessage); });
    expect(screen.getByText(account.email_address)).toBeTruthy();
    expect(window.location.search).toBe("");
    expect(client.getJob).toHaveBeenCalledOnce();
    expect(screen.queryByText(fullMessage.subject)).toBeNull();
    expect(screen.queryByText(chatMessages[1].content)).toBeNull();
    expect(screen.queryByText("筛选已完成")).toBeNull();
    expect((screen.getByRole("textbox", { name: "消息" }) as HTMLTextAreaElement).value).toBe("");
  });

  it("offers a recovery path when the local service is unavailable", async () => {
    const client = makeClient({ getStatus: vi.fn(async () => { throw new Error("offline"); }) });
    render(<ResumeScreeningWorkspace client={client} />);

    expect(await screen.findByRole("heading", { name: "工作台暂时无法连接" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "重新连接" })).toBeTruthy();
  });

  it("shows a loading state while the workspace session and data are being read", async () => {
    let resolveStatus: ((value: ResumeScreeningStatus) => void) | undefined;
    const statusPromise = new Promise<ResumeScreeningStatus>((resolve) => { resolveStatus = resolve; });
    const client = makeClient({ getStatus: vi.fn(() => statusPromise) });
    render(<ResumeScreeningWorkspace client={client} />);

    expect(screen.getByRole("heading", { name: "正在打开邮件工作台" })).toBeTruthy();
    await act(async () => {
      resolveStatus?.(readyStatus);
      await statusPromise;
    });
    expect(await screen.findByRole("heading", { name: "Frontdesk" })).toBeTruthy();
  });

  it("lets the user cancel an active job from the result summary", async () => {
    const running = makeJob({ status: "running", progress: { stage: "analyzing", scanned: 8, total: 18, processed: 5, candidates: 1 } });
    const client = makeClient({
      listJobs: vi.fn(async () => ({ items: [running] })),
      getJob: vi.fn(async () => running),
      cancelJob: vi.fn(async () => makeJob({ status: "cancelled" })),
    });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByRole("heading", { name: "正在筛选简历" });
    fireEvent.click(screen.getByRole("button", { name: "停止筛选" }));
    expect(await screen.findByRole("heading", { name: "筛选已停止" })).toBeTruthy();
    expect(client.cancelJob).toHaveBeenCalledWith("job-1");
  });

  it("follows the new job returned from retry without replacing the prior history record", async () => {
    const prior = makeJob({ status: "failed" });
    const retry = makeJob({ id: "job-2", status: "queued", results: [] });
    const pollCallbacks: Array<() => void> = [];
    const intervalSpy = vi.spyOn(window, "setInterval").mockImplementation(((callback: TimerHandler, delay?: number) => {
      if (delay === 1_500 && typeof callback === "function") pollCallbacks.push(callback as () => void);
      return 1;
    }) as typeof window.setInterval);
    const client = makeClient({
      listJobs: vi.fn(async () => ({ items: [prior] })),
      getJob: vi.fn(async (id) => id === "job-2" ? retry : prior),
      retryJob: vi.fn(async () => retry),
    });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByRole("heading", { name: "筛选未完成" });
    fireEvent.click(screen.getByRole("button", { name: "重新筛选" }));
    expect(await screen.findByRole("heading", { name: "任务已排队" })).toBeTruthy();
    await waitFor(() => expect(client.retryJob).toHaveBeenCalledWith("job-1"));
    expect(pollCallbacks).toHaveLength(1);
    await act(async () => {
      pollCallbacks[0]();
      await Promise.resolve();
    });
    expect(client.getJob).toHaveBeenCalledWith("job-2");
    intervalSpy.mockRestore();
  });

  it.each(["preview","late","mismatch"])("keeps an early draft read-only and scoped to its run (%s)",async mode=>{
    let finish!:()=>void, release!:()=>void;
    const waiting=new Promise<void>(resolve=>{finish=resolve});
    const reading=new Promise<void>(resolve=>{release=resolve});
    const saved=makeOutboxRecord({id:"early",body_text:"已核验的正文"});
    const final=makeOutboxRecord({id:"final",body_text:"最终正文"});
    const workspace=vi.fn(async()=>({running:true,stage:"正在汇总",draft_id:saved.id,draft_preview:"已过期的临时正文"}))
      .mockResolvedValueOnce({running:true,stage:"正在起草",draft_id:"",draft_preview:"未完成的正文"});
    const client=makeClient({
      workspace:workspace as NonNullable<ResumeScreeningClient["workspace"]>,
      getOutbox:vi.fn(async()=>{await reading;return mode==="mismatch"?final:saved}),
      sendChat:vi.fn(async()=>{await waiting;return {messages:[],job:null,outbox:final}}),
    });
    render(<ResumeScreeningWorkspace client={client}/>);
    const input=await screen.findByRole("textbox",{name:"消息"}) as HTMLTextAreaElement;
    vi.useFakeTimers({toFake:["setInterval","clearInterval"]});
    try {
      fireEvent.change(input,{target:{value:"写一封邮件"}});
      fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
      fireEvent.change(input,{target:{value:"下一条消息"}});
      await act(async()=>{await vi.advanceTimersByTimeAsync(500)});
      expect(screen.getByText("未完成的正文")).toBeTruthy();
      expect(client.getOutbox).not.toHaveBeenCalled();
      await act(async()=>{await vi.advanceTimersByTimeAsync(500)});
      expect(screen.queryByRole("region",{name:"临时草稿"})).toBeNull();
      expect(screen.queryByRole("button",{name:"停止并修改方向"})).toBeNull();
      expect(screen.queryByRole("button",{name:"停止分析"})).toBeNull();
      expect(client.getOutbox).toHaveBeenCalledWith(saved.id);
      if(mode!=="late")await act(async()=>release());
      await act(async()=>{await vi.advanceTimersByTimeAsync(1500)});
      expect(client.getOutbox).toHaveBeenCalledTimes(1);
      if(mode==="preview"){
        expect(screen.getByRole("region",{name:"草稿预览"}).textContent).toContain(saved.body_text);
        fireEvent.click(screen.getByRole("button",{name:"收起草稿"}));
        await act(async()=>{await vi.advanceTimersByTimeAsync(500)});
        expect(screen.queryByRole("region",{name:"草稿预览"})).toBeNull();
        fireEvent.click(screen.getByRole("button",{name:"查看草稿"}));
        expect(screen.getByRole("region",{name:"草稿预览"}).textContent).toContain(saved.body_text);
        expect(client.getOutbox).toHaveBeenCalledTimes(1);
      }
      if(mode==="mismatch")expect(screen.getByText(/暂时无法预览/)).toBeTruthy();
      expect(screen.queryByRole("button",{name:"发送邮件"})).toBeNull();
      await act(async()=>finish());
      const body=screen.getByDisplayValue(final.body_text) as HTMLTextAreaElement;
      fireEvent.change(body,{target:{value:"本人修改"}});
      if(mode==="late")await act(async()=>release());
      expect(screen.queryByRole("region",{name:"草稿预览"})).toBeNull();
      expect(screen.getByDisplayValue("本人修改")).toBe(body);
      expect(input.value).toBe("下一条消息");
      expect(client.sendChat).toHaveBeenCalledTimes(1);
      expect(client.updateOutbox).not.toHaveBeenCalled();
      expect(client.sendOutbox).not.toHaveBeenCalled();
    } finally {vi.useRealTimers()}
  });

  it.each(["success","lost"])("resumes a paused read explicitly, preserving the draft and original source (%s)",async mode=>{
    const thread={id:"a".repeat(32),count:2,hidden:0,title:"核对",view:"screening" as const,pinned:false,archived:false,updated_at:chatMessages[1].created_at};
    const reply={...chatMessages[1],job_id:undefined,run_id:"b".repeat(32),content:"查询中断"};
    const paused={conversation:thread,messages:[chatMessages[0],{...reply,read_resume:{revision:8,expires_at:Date.now()/1000+60}}]};
    const done={conversation:thread,messages:[chatMessages[0],{...reply,content:"已查到最新记录",mail_sources:[{id:"m",subject:"核对来源",number:1,origin:"mailbox"}]}]};
    const getChat=vi.fn<ResumeScreeningClient["getChat"]>().mockResolvedValueOnce(paused).mockResolvedValue(done);
    const workspace=vi.fn(async()=>{if(mode==="lost")throw Error("lost");return done});
    const client=makeClient({getChat,workspace:workspace as NonNullable<ResumeScreeningClient["workspace"]>});
    render(<ResumeScreeningWorkspace client={client}/>);
    const resume=await screen.findByRole("button",{name:"继续查询"});
    const input=screen.getByRole("textbox",{name:"消息"}) as HTMLTextAreaElement;
    fireEvent.change(input,{target:{value:"下一个问题"}});
    fireEvent.click(resume);
    await screen.findByText("已查到最新记录");
    expect(screen.getByText(/查看 1 封原件/)).toBeTruthy();
    expect(screen.queryByText("查询中断")).toBeNull();
    expect(input.value).toBe("下一个问题");
    expect(workspace).toHaveBeenCalledTimes(1);
    expect(workspace).toHaveBeenCalledWith("/chat",{method:"POST",body:{
      control:"resume",conversation_id:thread.id,run_id:reply.run_id,request_id:expect.stringMatching(/^[0-9a-f]{32}$/),revision:8,
    }});
    expect(client.sendChat).not.toHaveBeenCalled();
  });

  it("polls the workspace run and waits for a confirmed cancellation before restoring the draft",async()=>{
    let finish!:()=>void;
    const waiting=new Promise<void>(resolve=>{finish=resolve});
    const workspace=vi.fn(async()=>({running:true,stage:"查找原件",done:1,total:3}));
    const sendChat=vi.fn<ResumeScreeningClient["sendChat"]>(async()=>{
      await waiting;
      return {frontdesk:"cancelled",job:null,messages:[]};
    });
    const client=makeClient({workspace:workspace as NonNullable<ResumeScreeningClient["workspace"]>,sendChat});
    render(<ResumeScreeningWorkspace client={client}/>);
    const input=await screen.findByRole("textbox",{name:"消息"}) as HTMLTextAreaElement;
    vi.useFakeTimers({toFake:["setInterval","clearInterval"]});
    try {
      fireEvent.change(input,{target:{value:"查一下交期"}});
      fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
      const run=sendChat.mock.calls[0][0].run_id;
      expect(run).toMatch(/^[0-9a-f]{32}$/);
      await act(async()=>{await vi.advanceTimersByTimeAsync(500)});
      expect(workspace).toHaveBeenCalledWith(`/chat/review/${run}/status`,{method:"POST",body:{}});
      expect(screen.getByText("查找原件 · 1/3")).toBeTruthy();
      const stop=screen.getByRole("button",{name:"停止分析"}) as HTMLButtonElement;
      await act(async()=>{fireEvent.click(stop)});
      expect(workspace).toHaveBeenCalledWith(`/chat/review/${run}/cancel`,{method:"POST",body:{}});
      expect(stop.disabled).toBe(true);
      expect(screen.getByText(/已请求停止分析/)).toBeTruthy();
      expect(input.value).toBe("");
      await act(async()=>finish());
      expect(screen.getByText("已停止本次分析。")).toBeTruthy();
      expect(input.value).toBe("查一下交期");
      expect(screen.queryByRole("button",{name:"停止分析"})).toBeNull();
      await act(async()=>{await vi.advanceTimersByTimeAsync(3000)});
      expect(workspace).toHaveBeenCalledTimes(2);
    } finally {vi.useRealTimers()}
  });

  it("shows only provisional plain text, then merges direction on confirmed stop without replay",async()=>{
    let finish!:()=>void,release!:()=>void;
    const waiting=new Promise<void>(resolve=>{finish=resolve});
    const late=new Promise<void>(resolve=>{release=resolve});
    let polls=0;
    const workspace=vi.fn(async(path:string)=>{
      if(path.endsWith("/cancel"))return {running:true};
      if(++polls===3)await late;
      return {running:true,stage:"正在起草",activity:["已核对 3 封原件"],generated:22,
        draft_preview:["<b>您好</b>","<b>您好</b>，请查收。","过期预览"][polls-1]};
    });
    const client=makeClient({
      workspace:workspace as NonNullable<ResumeScreeningClient["workspace"]>,
      sendChat:vi.fn(async()=>{await waiting;return {frontdesk:"cancelled",job:null,messages:[]}}),
    });
    render(<ResumeScreeningWorkspace client={client}/>);
    const input=await screen.findByRole("textbox",{name:"消息"}) as HTMLTextAreaElement;
    vi.useFakeTimers({toFake:["setInterval","clearInterval"]});
    try {
      fireEvent.change(input,{target:{value:"帮我起草"}});
      fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
      await act(async()=>{await vi.advanceTimersByTimeAsync(500)});
      const draft=screen.getByRole("region",{name:"临时草稿"});
      expect(draft.textContent).toContain("未核验，未保存");
      expect(draft.textContent).toContain("<b>您好</b>");
      expect(draft.querySelector("b,button,a")).toBeNull();
      expect(screen.getByText("已核对 3 封原件")).toBeTruthy();
      expect(screen.getByText("答复已生成 22 字")).toBeTruthy();
      await act(async()=>{await vi.advanceTimersByTimeAsync(1000)});
      expect(draft.textContent).toContain("请查收。");
      expect(client.getOutbox).not.toHaveBeenCalled();
      fireEvent.change(input,{target:{value:"只要提纲"}});
      await act(async()=>{fireEvent.click(screen.getByRole("button",{name:"停止并修改方向"}))});
      expect(screen.queryByRole("region",{name:"临时草稿"})).toBeNull();
      expect(input.value).toBe("只要提纲");
      await act(async()=>finish());
      await act(async()=>release());
      expect(input.value).toBe("帮我起草\n\n补充要求：只要提纲");
      expect(screen.queryByText("过期预览")).toBeNull();
      expect(client.sendChat).toHaveBeenCalledTimes(1);
      expect(client.updateOutbox).not.toHaveBeenCalled();
      expect(client.sendOutbox).not.toHaveBeenCalled();
    } finally {vi.useRealTimers()}
  });

  it("keeps the actual reply when analysis has already ended before cancellation",async()=>{
    let finish!:()=>void;
    const waiting=new Promise<void>(resolve=>{finish=resolve});
    const client=makeClient({
      workspace:(async()=>({running:false})) as NonNullable<ResumeScreeningClient["workspace"]>,
      sendChat:async()=>{
        await waiting;
        return {frontdesk:"answer",job:null,messages:[
          {id:"a",role:"assistant",created_at:"2026-12-17",content:"已查到两条记录。"},
        ]};
      },
    });
    render(<ResumeScreeningWorkspace client={client}/>);
    const input=await screen.findByRole("textbox",{name:"消息"}) as HTMLTextAreaElement;
    fireEvent.change(input,{target:{value:"有几条记录"}});
    fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
    fireEvent.change(input,{target:{value:"再看明细"}});
    fireEvent.click(screen.getByRole("button",{name:"停止并修改方向"}));
    expect(await screen.findByText(/当前无法停止分析/)).toBeTruthy();
    await act(async()=>finish());
    expect(screen.getByText("已查到两条记录。")).toBeTruthy();
    expect(screen.queryByText(/已停止|无法停止/)).toBeNull();
    expect(input.value).toBe("再看明细");
  });

  it("echoes a greeting immediately, preserves the next draft and skips project reloads",async()=>{
    let finish!:()=>void;
    const waiting=new Promise<void>(resolve=>{finish=resolve});
    const projects=vi.fn(async()=>({account:null,projects:[],coverage:{},unassigned:[]}));
    const workspace=vi.fn(async()=>({running:false}));
    const client=makeClient({
      workspace:workspace as NonNullable<ResumeScreeningClient["workspace"]>,
      projects:projects as NonNullable<ResumeScreeningClient["projects"]>,
      sendChat:vi.fn(async()=>{
        await waiting;
        return {frontdesk:"greeting",job:null,view:"projects" as const,messages:[
          {id:"u",role:"user" as const,created_at:"2026-12-16",content:"你好"},
          {id:"a",role:"assistant" as const,created_at:"2026-12-16",content:"您好，有什么可以帮忙？"},
        ]};
      }),
    });
    render(<ResumeScreeningWorkspace client={client}/>);
    const input=await screen.findByRole("textbox",{name:"消息"}) as HTMLTextAreaElement;
    await waitFor(()=>expect(projects).toHaveBeenCalled());
    const calls=projects.mock.calls.length;
    fireEvent.change(input,{target:{value:"你好"}});
    fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
    expect(input.value).toBe("");
    expect(input.readOnly).toBe(false);
    expect(screen.getByText("你好").closest('[role="log"]')).toBeTruthy();
    fireEvent.change(input,{target:{value:"下一条"}});
    fireEvent.keyDown(input,{key:"Enter",ctrlKey:true});
    fireEvent.submit(input.form!);
    expect(client.sendChat).toHaveBeenCalledTimes(1);
    await act(async()=>finish());
    expect(screen.getByText("您好，有什么可以帮忙？")).toBeTruthy();
    expect(screen.getAllByText("你好")).toHaveLength(1);
    expect(input.value).toBe("下一条");
    expect(projects).toHaveBeenCalledTimes(calls);
    expect(workspace).not.toHaveBeenCalled();
  });

  it.each([["验证码 567891","cancelled"],["密件抄送 blind@example.test","error"]])("hides sensitive pending text and recovers both drafts (%s)",async(message,outcome)=>{
    let finish!:()=>void;
    const waiting=new Promise<void>(resolve=>{finish=resolve});
    const client=makeClient({sendChat:async()=>{
      await waiting;
      if(outcome==="error")throw new Error("offline");
      return {frontdesk:"cancelled",job:null,messages:[]};
    }});
    render(<ResumeScreeningWorkspace client={client}/>);
    const input=await screen.findByRole("textbox",{name:"消息"}) as HTMLTextAreaElement;
    fireEvent.change(input,{target:{value:message}});
    fireEvent.click(screen.getByRole("button",{name:"发送消息"}));
    expect(screen.getByRole("log").textContent).not.toMatch(/567891|blind@example.test/);
    fireEvent.change(input,{target:{value:"下一条"}});
    await act(async()=>finish());
    expect(input.value).toBe("下一条");
    fireEvent.click(screen.getByRole("button",{name:/切换草稿/}));
    expect(input.value).toBe(message);
    fireEvent.click(screen.getByRole("button",{name:/切换草稿/}));
    expect(input.value).toBe("下一条");
  });

  it("reports a mocked chat service failure and keeps the request available to retry", async () => {
    const client = makeClient({ sendChat: vi.fn(async () => { throw new Error("offline"); }) });
    render(<ResumeScreeningWorkspace client={client} />);

    await screen.findByRole("heading", { name: "Frontdesk" });
    const input = screen.getByRole("textbox", { name: "消息" });
    fireEvent.change(input, { target: { value: "筛选浦东新区会计简历" } });
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));

    const notice = await screen.findByText(/这条消息未能处理/);
    expect(notice.textContent).toContain("这条消息未能处理");
    expect((input as HTMLTextAreaElement).value).toBe("筛选浦东新区会计简历");
  });

  it("uses the chat view when present, otherwise opens existing mail history first", async () => {
    const record = makeOutboxRecord();
    const client = makeClient({ listOutbox: vi.fn(async () => ({ items: [record] })) });
    render(<ResumeScreeningWorkspace client={client} />);

    expect(await screen.findByRole("heading", { name: "邮件工作台", level: 2 })).toBeTruthy();
    expect(screen.getByRole("button", { name: "邮件" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByLabelText(/^收件人/)).toBeTruthy();

    expect(screen.queryByRole("button", {name:"简历筛选"})).toBeNull();
    fireEvent.click(screen.getByRole("button", {name:"更多"}));
    fireEvent.click(screen.getByRole("button", { name: "简历筛选" }));
    expect(await screen.findByText("结果会显示在这里")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "邮件" }));
    expect(screen.getByLabelText(/^收件人/)).toBeTruthy();

    const screeningViewClient = makeClient({
      getChat: vi.fn(async () => ({ messages: [], view: "screening" as const })),
      listOutbox: vi.fn(async () => ({ items: [record] })),
    });
    cleanup();
    render(<ResumeScreeningWorkspace client={screeningViewClient} />);
    await screen.findByRole("heading", { name: "Frontdesk" });
    expect(screeningViewClient.getChat).toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "更多" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(screen.getByRole("button", {name:"更多"}));
    expect(screen.getByRole("button", { name: "简历筛选" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.keyDown(document,{key:"Escape"});
    expect(screen.queryByRole("button",{name:"简历筛选"})).toBeNull();
  });

  it("switches to an outbox record returned by a natural-language email request", async () => {
    const existing = makeOutboxRecord();
    const drafted = makeOutboxRecord({ id: "outbox-new", to: ["hiring@example.test"] });
    const responseMessages: ResumeScreeningChatMessage[] = [
      { id: "user-new", role: "user", content: "给用人经理写一封邮件", created_at: "2026-10-21T11:02:00Z" },
      { id: "assistant-new", role: "assistant", content: "草稿已准备好，请在右侧检查。", created_at: "2026-10-21T11:02:01Z", outbox_id: drafted.id },
    ];
    const client = makeClient({
      listOutbox: vi.fn(async () => ({ items: [existing] })),
      sendChat: vi.fn(async () => ({ messages: responseMessages, job: null, view: "outbox" as const, outbox: drafted })),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByRole("heading", { name: "Frontdesk" });
    fireEvent.change(screen.getByRole("textbox", { name: "消息" }), { target: { value: "给用人经理写一封邮件" } });
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));

    expect(await screen.findByLabelText(/^收件人/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "邮件" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("草稿已准备好，请在右侧检查。")).toBeTruthy();
    expect(client.sendChat).toHaveBeenCalledWith({ message: "给用人经理写一封邮件", context: { outbox_id: existing.id, outbox_revision: existing.revision } });
  });

  it("keeps unsaved draft fields across send attempts and prevents switching until discarded", async () => {
    const draft = makeOutboxRecord();
    const other = makeOutboxRecord({ id: "other", subject: "另一封邮件" });
    const client = makeClient({
      listOutbox: async () => ({ items: [draft, other] }),
      getChat: async () => ({ messages: [{ ...chatMessages[1], outbox_id: other.id }] }),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    const message = await screen.findByRole("textbox", { name: "消息" });
    fireEvent.change(message, { target: { value: "确认发送" } });
    fireEvent.click(screen.getByRole("button", { name: "邮件记录" }));
    for (const [label, value] of [
      [/^收件人/, "replacement@example.test"], ["抄送", "copy@example.test"],
      ["密送", "private@example.test"], ["主题", "修改主题"], ["正文", "修改正文"],
    ] as const) {
      const field = screen.getByLabelText(label) as HTMLInputElement;
      const original = field.value;
      fireEvent.change(field, { target: { value } });
      expect(screen.getByText(/请先保存草稿或放弃修改/)).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
      fireEvent.keyDown(message, { key: "Enter", ctrlKey: true });
      fireEvent.submit(message.closest("form")!);
      fireEvent.click(screen.getByRole("button", { name: "查看邮件" }));
      fireEvent.click(screen.getByRole("button", { name: /另一封邮件/ }));
      fireEvent.click(screen.getByRole("button", { name: "刷新状态" }));
      expect(field.value).toBe(value);
      expect(client.sendChat).not.toHaveBeenCalled();
      expect(client.getOutbox).not.toHaveBeenCalled();
      expect(client.sendOutbox).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "放弃修改" }));
      expect(field.value).toBe(original);
    }
    expect(client.updateOutbox).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /另一封邮件/ }));
    expect(client.getOutbox).toHaveBeenCalledWith(other.id);
    await screen.findByLabelText("主题");
  });

  it("locks chat through save and submits only the displayed revision, then locks editing until chat returns", async () => {
    const draft = makeOutboxRecord({ bcc: ["private@example.test"] });
    const saved = { ...draft, revision: 2, body_text: "已修改的正文" };
    let finishSave!: (value: OutboxRecord) => void;
    let finishChat!: () => void;
    const save = new Promise<OutboxRecord>(resolve => { finishSave = resolve; });
    const response = new Promise<void>(resolve => { finishChat = resolve; });
    const client = makeClient({
      listOutbox: async () => ({ items: [draft] }),
      updateOutbox: vi.fn(() => save),
      sendChat: vi.fn(async () => {
        await response;
        return { messages: [], job: null, outbox: saved };
      }),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    const body = await screen.findByLabelText("正文") as HTMLTextAreaElement;
    const message = screen.getByRole("textbox", { name: "消息" });
    fireEvent.change(body, { target: { value: saved.body_text } });
    fireEvent.change(message, { target: { value: "确认发送" } });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    expect(screen.getByText(/正在更新邮件/)).toBeTruthy();
    fireEvent.submit(message.closest("form")!);
    expect(client.sendChat).not.toHaveBeenCalled();
    await act(async () => finishSave(saved));
    expect(body.value).toBe(saved.body_text);
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
    expect(client.sendChat).toHaveBeenCalledWith({
      message: "确认发送", context: { outbox_id: saved.id, outbox_revision: saved.revision },
    });
    expect(body.disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));
    expect(client.sendOutbox).not.toHaveBeenCalled();
    await act(async () => finishChat());
    expect(body.disabled).toBe(false);
  });

  it("keeps local edits and blocks chat delivery after a revision conflict", async () => {
    const client = makeClient({
      listOutbox: async () => ({ items: [makeOutboxRecord()] }),
      updateOutbox: async () => { throw Object.assign(new Error(), { code: "mail_outbox_revision_conflict" }); },
    });
    render(<ResumeScreeningWorkspace client={client} />);
    const body = await screen.findByLabelText("正文") as HTMLTextAreaElement;
    fireEvent.change(body, { target: { value: "本地正文" } });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText(/草稿已被其他操作更新/);
    const message = screen.getByRole("textbox", { name: "消息" });
    fireEvent.change(message, { target: { value: "发送草稿" } });
    fireEvent.submit(message.closest("form")!);
    expect(client.sendChat).not.toHaveBeenCalled();
    expect(body.value).toBe("本地正文");
  });

  it("shows the current screening result after an earlier mail conversation", async () => {
    const existing = makeOutboxRecord();
    const history: ResumeScreeningChatMessage[] = [
      { id: "old-mail", role: "assistant", content: "草稿已保存。", created_at: existing.created_at, outbox_id: existing.id },
      ...chatMessages,
    ];
    const client = makeClient({
      listOutbox: vi.fn(async () => ({ items: [existing] })),
      sendChat: vi.fn(async () => ({ messages: history, job: makeJob(), view: "screening" as const })),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByRole("heading", { name: "邮件工作台", level: 2 });
    fireEvent.change(screen.getByRole("textbox", { name: "消息" }), { target: { value: "查看筛选结果" } });
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
    expect(await screen.findByRole("heading", { name: "筛选已完成" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "更多" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(screen.getByRole("button", {name:"更多"}));
    expect(screen.getByRole("button", { name: "简历筛选" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.keyDown(document,{key:"Escape"});
    expect(screen.queryByRole("button",{name:"简历筛选"})).toBeNull();
  });

  it("saves edited draft fields before sending with the returned revision", async () => {
    const draft = makeOutboxRecord();
    const saved = makeOutboxRecord({ revision: 2, to: ["candidate@example.test", "manager@example.test"], subject: "新的面试邀请", body_text: "请于周五参加面试。" });
    const client = makeClient({
      listOutbox: vi.fn(async () => ({ items: [draft] })),
      updateOutbox: vi.fn(async () => saved),
      sendOutbox: vi.fn(async () => makeOutboxRecord({ ...saved, status: "sending" })),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByRole("heading", { name: "邮件工作台", level: 2 });
    fireEvent.change(screen.getByLabelText(/^收件人/), { target: { value: "candidate@example.test, manager@example.test" } });
    fireEvent.change(screen.getByLabelText("主题"), { target: { value: "新的面试邀请" } });
    fireEvent.change(screen.getByLabelText("正文"), { target: { value: "请于周五参加面试。" } });
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));

    const confirm = await screen.findByRole("button", { name: "确认发送" });
    expect(client.sendOutbox).not.toHaveBeenCalled();
    fireEvent.click(confirm);
    await waitFor(() => expect(client.sendOutbox).toHaveBeenCalledWith("outbox-1", { revision: 2 }));
    expect(client.updateOutbox).toHaveBeenCalledWith("outbox-1", {
      revision: 1,
      to: ["candidate@example.test", "manager@example.test"],
      subject: "新的面试邀请",
      body_text: "请于周五参加面试。",
    });
    expect(await screen.findByText("发送请求已提交，正在查询发送进度。")).toBeTruthy();
  });

  it("allows saving a draft with no recipients, but does not send it", async () => {
    const draft = makeOutboxRecord({ to: [] });
    const client = makeClient({ listOutbox: vi.fn(async () => ({ items: [draft] })) });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByRole("heading", { name: "邮件工作台", level: 2 });
    fireEvent.change(screen.getByLabelText("正文"), { target: { value: "先保存正文，稍后补充收件人。" } });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await waitFor(() => expect(client.updateOutbox).toHaveBeenCalledWith("outbox-1", {
      revision: 1,
      to: [],
      subject: "面试邀请",
      body_text: "先保存正文，稍后补充收件人。",
    }));
    expect(client.sendOutbox).not.toHaveBeenCalled();
  });

  it("blocks unknown retries and allows downloading sent items in a partial batch", async () => {
    const unknown = makeOutboxRecord({ id: "outbox-unknown", status: "unknown", items: [
      { id: "item-unknown", subject: "简历转发", status: "unknown", source_result_id: "result-1", message_id: null, error_code: "send_result_unknown", sent_copy_status: "unknown" },
    ] });
    const partial = makeOutboxRecord({ id: "outbox-partial", kind: "forward", status: "partial", source_job_id: "job-1", items: [
      { id: "item-sent", subject: "张女士简历", status: "sent", source_result_id: "result-1", message_id: "message-1", error_code: null, sent_copy_status: "saved" },
      { id: "item-failed", subject: "李女士简历", status: "failed", source_result_id: "result-2", message_id: null, error_code: "send_failed", sent_copy_status: "pending" },
    ] });
    const client = makeClient({
      listOutbox: vi.fn(async () => ({ items: [unknown, partial] })),
      getOutbox: vi.fn(async (id: string) => id === partial.id ? partial : unknown),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByText("发送结果尚不明确。为避免重复发送，请先核对邮箱中的发件记录；确认状态前不能再次发送。");
    expect(screen.queryByRole("button", { name: "发送邮件" })).toBeNull();
    expect(client.sendOutbox).not.toHaveBeenCalled();
    expect(screen.queryByRole("navigation", { name: "邮件记录历史" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "邮件记录" }));
    fireEvent.click(screen.getByRole("button", { name: /部分未发送/ }));
    expect(await screen.findByRole("button", { name: "重试未完成的邮件" })).toBeTruthy();
    expect(screen.queryByRole("navigation", { name: "邮件记录历史" })).toBeNull();
    expect(screen.getByRole("link", { name: "下载此封 (.eml)" }).getAttribute("href"))
      .toBe("/api/workspace/outbox/outbox-partial/messages/item-sent/raw");
  });

  it("preserves a draft and blocks another send when the outcome cannot be confirmed", async () => {
    const draft = makeOutboxRecord();
    const client = makeClient({
      listOutbox: vi.fn(async () => ({ items: [draft] })),
      sendOutbox: vi.fn(async () => { throw new Error("connection lost"); }),
      getOutbox: vi.fn(async () => { throw new Error("connection lost"); }),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByRole("heading", { name: "邮件工作台", level: 2 });
    await waitFor(() => expect(screen.getByRole("button", { name: "发送邮件" }).hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));

    expect(await screen.findByText("未能确认发送结果。为避免重复发送，请刷新状态并核对邮箱后再操作。")).toBeTruthy();
    expect(screen.getAllByRole("alert").some((item) => item.textContent?.includes("发送结果尚不明确"))).toBe(true);
    expect(screen.getByLabelText(/^收件人/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "发送邮件" }).hasAttribute("disabled")).toBe(true);
    expect(client.sendOutbox).toHaveBeenCalledTimes(1);
  });

  it("explains a rejected oversized message without exposing the server code", async () => {
    const draft = makeOutboxRecord();
    const tooLarge = Object.assign(new Error("large message"), { status: 422, code: "mail_outbox_message_too_large" });
    const client = makeClient({
      listOutbox: vi.fn(async () => ({ items: [draft] })),
      sendOutbox: vi.fn(async () => { throw tooLarge; }),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByRole("heading", { name: "邮件工作台", level: 2 });
    await waitFor(() => expect(screen.getByRole("button", { name: "发送邮件" }).hasAttribute("disabled")).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));

    const message = await screen.findByRole("alert");
    expect(message.textContent).toContain("邮件内容及附件过大，请减少附件或分开发送。");
    expect(message.textContent).not.toContain("mail_outbox_message_too_large");
    expect(screen.getByRole("button", { name: "发送邮件" }).hasAttribute("disabled")).toBe(false);
  });

  it("polls a sending record and refreshes the history after the server confirms receipt", async () => {
    const sending = makeOutboxRecord({ status: "sending" });
    const sent = makeOutboxRecord({ status: "sent", items: [
      { id: "item-sent", subject: "面试邀请", status: "sent", source_result_id: null, message_id: "message-1", error_code: null, sent_copy_status: "saved" },
    ] });
    const pollCallbacks: Array<() => void> = [];
    const intervalSpy = vi.spyOn(window, "setInterval").mockImplementation(((callback: TimerHandler, delay?: number) => {
      if (delay === 1_500 && typeof callback === "function") pollCallbacks.push(callback as () => void);
      return 1;
    }) as typeof window.setInterval);
    const client = makeClient({
      listOutbox: vi.fn(async () => ({ items: [sending] })),
      getOutbox: vi.fn(async () => sent),
    });
    render(<ResumeScreeningWorkspace client={client} />);
    await screen.findByText("正在查询服务器发送状态…");
    expect(screen.queryByRole("button", { name: "发送邮件" })).toBeNull();
    await act(async () => {
      pollCallbacks[pollCallbacks.length - 1]();
      await Promise.resolve();
    });
    expect(await screen.findByText("已发送（服务器已接收）。")).toBeTruthy();
    expect(screen.getByRole("link", { name: "下载已发邮件 (.eml)" }).getAttribute("href"))
      .toBe("/api/workspace/outbox/outbox-1/messages/item-sent/raw");
    expect(client.listOutbox).toHaveBeenCalledTimes(2);
    intervalSpy.mockRestore();
  });
});
