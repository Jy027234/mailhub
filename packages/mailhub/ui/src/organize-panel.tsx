import { useEffect, useState } from "react";
import "./organize-panel.css";

const stages = {
  planning:"正在理解要求", reading:"正在读取邮件", analyzing:"正在分类", summarizing:"正在汇总",
  completed:"整理完成", partial:"部分完成", cancelled:"已停止", interrupted:"已中断", failed:"整理失败",
};
type Stage = keyof typeof stages;
function active(stage:Stage) {
  return ["planning","reading","analyzing","summarizing"].includes(stage);
}
interface OrganizedMail {
  id:string; subject:string; sender:string; date:string; folder:string;
  group:string; summary:string; quote:string; partial:boolean;
}
export interface Organization {
  id:string; request:string; created_at:string; model:string; status:Stage; error:string|null;
  plan:{scope:"inbox"|"sent"|"both"; start:string|null; end:string|null; limit:number|null; groups:string[]; criteria:string}|null;
  coverage:Array<{folder:string;visible:number;known:number;complete:boolean}>;
  total:number; analyzed:number; failed:number; partial:number; protected:number; undated:number;
  summary:string; sampled?:number; items:OrganizedMail[];
}
export type GetOrganization = (id:string,cancel?:boolean)=>Promise<Organization>;
interface Props {
  id:string; load:GetOrganization; open:(id:string)=>void; reuse:(text:string)=>void; hasDraft:boolean;
  onError:(error:unknown)=>void;
  onProgress:(notice:{id:string;text:string})=>void;
}
export const sortPrompts=[
  ["按事项","整理近 7 天收件箱，按待回复、待跟进和仅供了解分类，汇总重要事项"],
  ["找报价","筛选最近 30 天的报价邮件，按供应商分类并汇总价格与交期"],
  ["查进度","整理本周收件箱和已发送邮件，按项目分组并总结最新进展"],
];

function chatStatus(job:Organization) {
  const stage=stages[job.status];
  if(active(job.status)) return stage+"。整理期间可以切换对话。";
  if(job.status==="failed") return "本轮整理失败。请查看右侧提示，可复用原要求重试。";
  const groups=new Map<string,number>();
  for(const item of job.items) groups.set(item.group,(groups.get(item.group)??0)+1);
  const details=Array.from(groups,([name,n])=>name+" "+n+" 封");
  return stage+"。已分析 "+job.analyzed+" 封，命中 "+job.items.length+" 封。"+
    (details.length && details.length<=5 ? "\n"+details.join("、")+"。" : "");
}

export function OrganizePanel({id,load,open,reuse,hasDraft,onError,onProgress}:Props) {
  const [job,setJob]=useState<Organization>();
  const [error,setError]=useState(false);
  const [version,refresh]=useState(0);
  const [stopping,setStopping]=useState(false);
  const [filter,setFilter]=useState("");
  const [query,setQuery]=useState("");
  const [limit,show]=useState(20);
  useEffect(()=>{
    if(job) onProgress({id:job.id,text:chatStatus(job)});
  },[job,onProgress]);
  useEffect(()=>{
    if(!id || stopping) return;
    let valid=true;
    let timer:number|undefined;
    async function poll(){
      try {
        const next=await load(id);
        if(!valid) return;
        setJob(next);
        setError(false);
        if(active(next.status)) timer=window.setTimeout(poll,1800);
      } catch(e) {
        if(valid){setError(true);onError(e);}
      }
    }
    void poll();
    return ()=>{valid=false;window.clearTimeout(timer);};
  },[id,load,stopping,version,onError]);

  async function stop(){
    setStopping(true);
    try{ setJob(await load(id,true)); }
    catch(e){setError(true);onError(e);}
    finally{setStopping(false);}
  }
  if(!id) return <section className="org-panel org-start" aria-label="快速整理">
    <div className="org-kicker">快速整理 · 只读</div>
    <h2>你想怎样整理邮件？</h2>
    <p>在对话里说明要找哪些邮件、怎么分组，以及你希望看到的重点。</p>
    <div className="org-guide">
      <h3>例如，梳理本周要跟进的事</h3>
      <dl>
        <div><dt>范围</dt><dd>本周收到的邮件</dd></div>
        <div><dt>条件</dt><dd>只看涉及报价或交期的往来</dd></div>
        <div><dt>分组</dt><dd>按客户分类，列出需要回复的问题</dd></div>
      </dl>
      <button type="button" disabled={hasDraft} onClick={()=>reuse("整理本周收到的邮件，只看涉及报价或交期的往来，按客户分类，列出需要回复的问题")}>填入对话框 →</button>
    </div>
    <p className="org-muted">默认查看最近 7 天的收件箱，也可以指定已发送、时间范围或最近几封。使用已配置的模型分析邮件节选，原邮件保持不变。</p>
  </section>;

  const problem=error && <p role="alert" className="org-warn">未能读取最新的整理进度。<button type="button" onClick={()=>refresh(n=>n+1)}>重新加载</button></p>;
  if(!job) return <section className="org-panel">{problem||<p role="status">正在加载整理记录…</p>}</section>;
  const running=active(job.status);
  const counts=new Map<string,number>();
  for(const item of job.items)counts.set(item.group,(counts.get(item.group)??0)+1);
  const matches=job.items.filter(m=>(!filter||filter===m.group)&&[m.subject,m.sender,m.summary,m.quote,m.group]
    .some(s=>s.toLowerCase().includes(query.trim().toLowerCase())));
  const plan=job.plan;
  const processed=job.analyzed+job.failed+job.protected;
  const incomplete=job.coverage.some(c=>!c.complete);
  const scope=plan && {inbox:"收件箱",sent:"已发送",both:"收件箱和已发送"}[plan.scope];
  return <section className="org-panel" aria-label="快速整理">
    <div className="org-head">
      <div><div className="org-kicker">{job.created_at.slice(0,16).replace("T"," ")} · 只读</div><h2>快速整理</h2></div>
      <div className="org-actions">
        <span role="status">{stages[job.status]}</span>
        {running ? <button type="button" disabled={stopping} onClick={()=>void stop()}>{stopping?"正在停止":"停止整理"}</button>
          : <button type="button" disabled={hasDraft} onClick={()=>reuse(job.request)}>复用要求</button>}
      </div>
    </div>
    <p className="org-request">{job.request}</p>
    {plan && <div className="org-muted">{scope} · {plan.start||plan.end ? (plan.start||"最早")+" 至 "+(plan.end||"今天") : "服务器可见范围"}{plan.limit?" · 最近 "+plan.limit+" 封":""}</div>}
    {running && <progress aria-label="整理进度" value={job.total?processed:undefined} max={job.total||1}/>}
    {problem}
    {job.error && <p role="alert" className="org-warn">{job.error==="summary_failed"?"汇总未生成，仍可查看逐封分类和依据。":job.error==="model_failed"?"模型未能完成分析，请检查网关或简化要求后重试。":job.error==="read_failed"?"未能读取指定邮箱或文件夹，请检查邮箱连接和收取范围。":"整理中断，请复用要求重试。"}</p>}
    <div className="org-metrics">
      {[[job.total,"范围内"],[job.analyzed,"已分析"],[job.items.length,"命中邮件"],[counts.size,"分类"]].map(([n,label])=><div key={label}><b>{n}</b>{label}</div>)}
    </div>
    {job.coverage.length>0 && <details className="org-coverage">
      <summary>{job.coverage.map(c=>c.folder+"可见 "+c.visible+" 封").join(" · ")}
        {incomplete?" · 覆盖不完整":""}{job.partial?" · "+job.partial+" 封仅分析部分内容":""}{job.protected?" · 敏感跳过 "+job.protected+" 封":""}{job.failed?" · 未核实 "+job.failed+" 封":""}{!running&&processed<job.total?" · 未处理 "+(job.total-processed)+" 封":""}</summary>
      <p>{job.coverage.map(c=>c.folder+"服务器报告 "+c.known+" 封，读取邮件头 "+c.visible+" 封").join("。")}。仅分析服务器开放的邮件。已排除 {job.undated} 封日期不明邮件。</p>
      <p>使用 {job.model} 分析主题、正文和可提取的附件节选。验证码、简历等敏感邮件会跳过。{job.partial} 封内容不完整。读取失败或分类依据无法核实的邮件不计入命中。</p>
    </details>}
    {job.summary && <div className="org-summary"><h3>整理摘要</h3>
      {job.summary.split(/\n+|(?<=[。！？])(?=[^，。！？：\n]{1,10}：)/u).filter(Boolean).map((line,i)=><p key={i}>{line}</p>)}
      {plan?.scope==="inbox" && (counts.has("待回复")||job.request.includes("回复")) &&
        <small>仅依据收件箱判断，未核对你是否已回复。</small>}
      {job.sampled!==undefined && job.sampled<job.items.length && <small>汇总依据全部分类计数及其中 {job.sampled} 封的摘要。</small>}</div>}
    {!job.items.length && !running && !job.error && <p className="org-empty">{job.status==="cancelled"||job.status==="interrupted"?"整理未完成。":!job.total?"指定范围内没有可见邮件。":!job.analyzed?"范围内没有可供分析的邮件。":"已分析邮件中没有符合条件的结果。"}可调整范围或筛选条件后再试。</p>}
    {job.items.length>0 && <>
      <div className="org-results-head"><h3>分类结果</h3>
        <input type="search" aria-label="搜索整理结果" placeholder="搜索主题、发件人或摘要" value={query} onChange={e=>{setQuery(e.target.value);show(20);}}/>
      </div>
      <div className="org-groups" role="group" aria-label="按分类查看">
        {["",...(plan?.groups??[]).filter(label=>counts.has(label))].map(name=><button key={name} type="button" aria-pressed={filter===name}
          onClick={()=>{setFilter(name);show(20);}}>{name||"全部"} <b>{name?counts.get(name):job.items.length}</b></button>)}
      </div>
      {matches.slice(0,limit).map(item=><article key={item.id} className="org-row">
        <div className="org-meta"><strong>{item.group}</strong><span>{item.folder} · {item.sender}</span>
          <time>{item.date.slice(0,16).replace("T"," ")}</time></div>
        <h4>{item.subject||"（无主题）"}</h4><p>{item.summary}</p>
        <div className="org-source"><details><summary>原文依据{item.partial?" · 内容节选":""}</summary><blockquote>{item.quote}</blockquote></details>
          <button type="button" onClick={()=>open(item.id)}>查看原始邮件 ↗</button></div>
      </article>)}
      {!matches.length && <p className="org-empty">当前分类没有匹配的邮件，请调整搜索内容。</p>}
      {matches.length>limit && <button type="button" onClick={()=>show(n=>n+20)}>显示更多（剩余 {matches.length-limit} 封）</button>}
    </>}
  </section>;
}
