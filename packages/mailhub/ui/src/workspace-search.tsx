import { isHosted } from "./hosted-account.js";
import { MagnifyingGlassIcon } from "@phosphor-icons/react/dist/csr/MagnifyingGlass";
import { useEffect, useRef, useState } from "react";

export interface Hit {id:string;kind:string;title:string;detail?:string;origin?:"mailbox"}
export type Search=(query:string)=>Promise<{items:Hit[]}>;
export function WorkspaceSearch({search,choose}:{search:Search;choose:(hit:Hit)=>void}) {
  const dialog=useRef<HTMLDialogElement>(null);
  const [query,setQuery]=useState("");
  const [items,setItems]=useState<Hit[]>([]);
  const [status,setStatus]=useState("");
  useEffect(()=>{
    function key(e:KeyboardEvent){
      if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="k"&&!document.querySelector("dialog[open]")){
        e.preventDefault();dialog.current?.showModal();
      }
    }
    window.addEventListener("keydown",key);return ()=>window.removeEventListener("keydown",key)
  },[]);
  useEffect(()=>{
    let live=true;
    setItems([]); setStatus(query.trim()?"正在查找…":"");
    if(!query.trim())return;
    const timer=setTimeout(()=>void search(query).then(r=>{
      if(live){setItems(r.items);setStatus(r.items.length?"":`${isHosted() ? "工作台" : "本机"}记录中没有找到，请换个关键词。`)}
    }).catch(()=>{if(live)setStatus("搜索失败，请重试。")}),320);
    return ()=>{live=false;clearTimeout(timer)};
  },[query,search]);
  return <>
    <button type="button" className="fd-entry" aria-label="搜索" title="搜索工作台 · Ctrl + K" onClick={()=>dialog.current?.showModal()}><MagnifyingGlassIcon size={22}/></button>
    <dialog ref={dialog} className="desk-search" aria-label="搜索工作台" onClose={()=>setQuery("")}>
      <div className="work-brief-head"><h2>搜索工作台</h2><button type="button" onClick={()=>dialog.current?.close()}>关闭</button></div>
      <input autoFocus type="search" maxLength={140} value={query} onChange={e=>setQuery(e.target.value)} placeholder="项目、邮件、附件、联系人或对话" aria-label="搜索关键词"/>
      <small>搜索当前账号的邮件、项目归档、近期发件及对话。正文和附件仅限已建立{isHosted() ? "服务端" : "本地"}索引的内容。</small>
      <div role="status">{status}</div>
      {items.map(h=><button className="desk-hit" type="button" key={h.kind+h.id} onClick={()=>{dialog.current?.close();choose(h)}}>
        <small>{h.kind}　{h.detail}</small>{h.title}
      </button>)}
    </dialog>
  </>
}
