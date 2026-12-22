import { GearSixIcon } from "@phosphor-icons/react/dist/csr/GearSix";
import { BellIcon } from "@phosphor-icons/react/dist/csr/Bell";
import { SidebarSimpleIcon } from "@phosphor-icons/react/dist/csr/SidebarSimple";
import { PaperPlaneTiltIcon } from "@phosphor-icons/react/dist/csr/PaperPlaneTilt";
import { XIcon } from "@phosphor-icons/react/dist/csr/X";
import { PaperclipIcon } from "@phosphor-icons/react/dist/csr/Paperclip";
import { ArrowUpRightIcon } from "@phosphor-icons/react/dist/csr/ArrowUpRight";
import { CaretDownIcon } from "@phosphor-icons/react/dist/csr/CaretDown";
import { AssistantAnswer, cleanAnswer, type MailSource } from "./assistant-answer.js";
import {WorkspaceSearch,type Search,type Hit} from "./workspace-search.js";
import {Desk,type Focus} from "./workday.js";
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import {AssistantPanel,usePersonal,type AssistantRequest} from "./assistant-panel.js";
import { OrganizePanel, sortPrompts, type GetOrganization, type Organization } from "./organize-panel.js";
import { ConversationHistory, ConversationTools, WorkspaceNavigation, type ChatSnapshot, type Conversation, type SearchHistory, type ThreadCommand, type WorkspaceView } from "./workspace-chat.js";
import type { TrackerTab } from "./discovery-report.js";
import { ProjectPanel, type Period, type ProjectRequest } from "./project-panel.js";
import { EmailBody } from "./email-body.js";
import { GatewayProfiles } from "./gateway-profiles.js";
import { MailboxPanel } from "./mailbox-panel.js";
import { OutboxPanel, SavedDraftPreview, type OutboxGuard } from "./outbox-panel.js";
import { WorkspaceAppearanceProvider, WorkspaceAppearanceSettings } from "./workspace-appearance.js";
import { WorkBuddySettings } from "./workbuddy-settings.js";
import { AccountButton, HostedGate, hostedFetch, isHosted, MessageDownload, useHostedSession, type HostedSession } from "./hosted-account.js";

export type ResumeScreeningJobStatus =
  | "queued"
  | "running"
  | "completed"
  | "partial"
  | "failed"
  | "cancelled"
  | "interrupted";

export type ResumeScreeningGatewayStatus = "ready" | "unavailable" | "unconfigured" | "unknown";

export interface ResumeScreeningAccount {
  email_address: string | null;
  connected: boolean;
  custom_servers?: boolean;
  imap_host?: string;
  imap_port?: number;
  smtp_host?: string;
  smtp_port?: number;
}

type MailboxInput = Pick<ResumeScreeningAccount, "imap_host"|"imap_port"|"smtp_host"|"smtp_port"> & {
  email_address: string;
  authorization_code: string;
};
type MailboxCheck = {
  imap: {ok:true; visible:number; reported:number} | {ok:false; code:string};
  smtp: {ok:boolean; code?:string};
};

export interface ResumeScreeningGateway {
  status: ResumeScreeningGatewayStatus;
  model?: string | null;
  base_url?: string | null;
  code?: string | null;
}

export interface ResumeScreeningStatus {
  assistant_available?: boolean;
  account: ResumeScreeningAccount;
  gateway: ResumeScreeningGateway;
  active_job_id: string | null;
  folders?: Array<{ name: string; folder_ref: string }>;
}

export interface ResumeScreeningCriteria {
  residence: string;
  salary_min: number;
  salary_max: number;
  skill: "成本核算";
  folders: string[];
}

export interface ResumeScreeningCoverage {
  folder: string;
  reported_total: number;
  visible_count: number;
  read_count: number;
  complete: boolean;
  gaps: string[];
}

export interface ResumeScreeningResult {
  id: string;
  source: {
    folder: string;
    uid: string | number;
    date: string;
    subject: string;
  };
  name: string;
  residence: string;
  residence_evidence?: string;
  salary_evidence: string;
  cost_evidence: string;
  group: string;
  followup: string;
  notes: string[];
  status: "reviewed" | "needs_review" | "error";
}

export interface ResumeScreeningJob {
  id: string;
  status: ResumeScreeningJobStatus;
  created_at: string;
  criteria: ResumeScreeningCriteria;
  progress: {
    stage: string;
    scanned: number;
    total: number | null;
    processed: number;
    candidates: number;
  };
  coverage: ResumeScreeningCoverage[];
  results: ResumeScreeningResult[];
  error_code: string | null;
}

type MailAction = "reply" | "forward" | "summary";
interface FocusedMail {
  origin: string;
  ids: string[];
  action?: MailAction;
  request_id?:string;
}

// Never echo credentials or blind recipients while waiting for server redaction.
function pendingPreview(message:string) {
  if (/密送|暗送|(?:秘密|密件|隐秘|隐藏|密|暗)\s*抄送|bcc/i.test(message)) return "密送信息已隐藏";
  if (/验证码|密码|安全码|登录验证|口令|授权码|动态码|密钥|passcode|password|verification code|security code|otp|token|api[_ -]?key|^\d{4,8}$/i.test(message)) return "已隐藏验证信息";
  return message;
}

type ChatDraft = {text:string; unsent:string[]};
const newRunId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),byte=>byte.toString(16).padStart(2,"0")).join("");
type ReviewProgress = {
  running:boolean; stage?:string; done?:number; total?:number; draft_id?:string;
  activity?:string[]; draft_preview?:string; generated?:number; committing?:boolean; revision?:number;
};
type ChatReview = {
  id:string; status?:string; stopping?:boolean; draftId?:string; preview?:OutboxRecord|"error";
  collapsed?:boolean; activity?:string[]; temporary?:string; generated?:number; committing?:boolean;
};

export interface ResumeScreeningChatMessage {
  run_id?: string;
  read_resume?: {revision:number; expires_at:number};
  steps?: Array<{kind:"task"|"event"|"progress";number:number;project:string;text:string;day:string;clock:string;quote:string;remind?:boolean;expected_day?:string;expected_clock?:string;outcome?:string}>;
  resolution?:string;
  mail_sources?: MailSource[];
  id: string;
  role: "user" | "assistant";
  content: string;
  created_at: string;
  job_id?: string;
  organize_id?: string;
  outbox_id?: string;
}

export interface OutboxItem {
  id: string;
  subject: string;
  status: "pending" | "sending" | "sent" | "failed" | "unknown";
  source_result_id: string | null;
  message_id: string | null;
  error_code: string | null;
  sent_copy_status: "pending" | "saved" | "failed" | "unknown";
}

export type OutboxAttachment = { id: string; name: string; size: number };
export type OutboxAttachmentInput = { id: string } | { name: string; data_base64: string };

export interface OutboxRecord {
  id: string;
  kind: "compose" | "reply" | "forward";
  status: "draft" | "sending" | "sent" | "partial" | "failed" | "unknown";
  revision: number;
  created_at: string;
  updated_at: string;
  sender: string;
  to: string[];
  cc?: string[];
  bcc?: string[];
  attachments?: OutboxAttachment[];
  has_source?: boolean;
  requires_review?: boolean;
  subject: string;
  body_text: string;
  source_job_id: string | null;
  source_result_ids: string[];
  error_code: string | null;
  items: OutboxItem[];
}

export interface ResumeScreeningChatContext {
  mail?: FocusedMail;
  view?:WorkspaceView;scope?:string;group?:string;task?:string;source?:string;
  mode?: "organize";
  organize_id?: string;
  project_code?: string;
  outbox_id?: string;
  outbox_revision?: number;
  job_id?: string;
}

export interface ResumeScreeningChatResponse {
  evidence?:string;
  conversation?: Conversation;
  project_code?: string | null;
  project_tab?: TrackerTab;
  period?: Period;
  messages: ResumeScreeningChatMessage[];
  job: ResumeScreeningJob | null;
  view?: WorkspaceView;
  frontdesk?: string;
  organize_id?: string;
  outbox?: OutboxRecord | null;
}

export interface ResumeScreeningAttachment {
  inline?: boolean;
  engine?: string;
  pages?: number;
  tables?: number;
  name: string;
  mime: string;
  text: string;
  status: string;
}

export interface ResumeScreeningFullMessage {
  subject: string;
  sender: string;
  to: string | string[];
  date: string;
  body_text: string;
  body_html?: string | null;
  inline_images?: Record<string, string>;
  attachments: ResumeScreeningAttachment[];
  issues: Array<string | { code: string; message?: string }>;
  truncated: boolean;
}

export type WorkspaceRequest = <T = unknown>(path: string, options?: {method?:string;body?:unknown}) => Promise<T>;

export interface ResumeScreeningClient {
  workspace?: WorkspaceRequest;
  projects?: ProjectRequest;
  createSession(token: string): Promise<void>;
  getStatus(): Promise<ResumeScreeningStatus>;
  connectMailbox(input: MailboxInput): Promise<unknown>;
  checkMailbox?(input: MailboxInput): Promise<MailboxCheck>;
  configureGateway(input: { base_url: string; model: string; api_key: string }): Promise<unknown>;
  checkGateway(): Promise<unknown>;
  listJobs(): Promise<{ items: ResumeScreeningJob[] }>;
  getJob(id: string): Promise<ResumeScreeningJob>;
  cancelJob(id: string): Promise<ResumeScreeningJob>;
  retryJob(id: string): Promise<ResumeScreeningJob>;
  getChat(): Promise<ChatSnapshot>;
  search?:Search;
  history?: SearchHistory;
  organize?: GetOrganization;
  assistant?: AssistantRequest;
  observeProject?:(scope:string,project:string)=>Promise<unknown>;
  manageChat?(command: ThreadCommand & { current: string; keep_empty: boolean }): Promise<ChatSnapshot>;
  sendChat(input: { message: string; context?: ResumeScreeningChatContext; conversation_id?: string; run_id?: string }): Promise<ResumeScreeningChatResponse>;
  listOutbox(): Promise<{ items: OutboxRecord[] }>;
  getOutbox(id: string): Promise<OutboxRecord>;
  updateOutbox(id: string, input: { revision: number; to: string[]; cc?: string[]; bcc?: string[]; subject: string; body_text: string; attachments?: OutboxAttachmentInput[] }): Promise<OutboxRecord>;
  sendOutbox(id: string, input: { revision: number }): Promise<OutboxRecord>;
  getFullMessage(jobId: string, resultId: string): Promise<ResumeScreeningFullMessage>;
}

class ResumeScreeningRequestError extends Error {
  constructor(readonly status: number, readonly code: string | null = null) {
    super(status === 401 ? "unauthorized" : code ?? "request_failed");
    this.name = "ResumeScreeningRequestError";
  }
}

/** Same-origin API adapter. Secrets are submitted only in request bodies and are never retained here. */
const workspaceApi = (request: WorkspaceRequest): ResumeScreeningClient => ({
  workspace: (path, options) => request("/api/workspace" + path, options),
  observeProject:(scope,project)=>request("/api/workspace/assistant/interest",{method:"POST",body:{scope,project}}),
  assistant: body=>request("/api/workspace/assistant",body?{method:"POST",body}:{}),
  organize: (id, cancel) => request<Organization>("/api/workspace/organize/"+encodeURIComponent(id)+(cancel?"/cancel":""),cancel?{method:"POST"}:{}),
  projects: (path, options) => request("/api/workspace/projects" + path, options),
  async createSession(token) {
    await request("/api/workspace/session", { method: "POST", body: { token } });
  },
  getStatus: () => request<ResumeScreeningStatus>("/api/workspace/status"),
  connectMailbox: (input) => request<ResumeScreeningAccount>("/api/workspace/connect", { method: "POST", body: input }),
  checkMailbox: (input) => request<MailboxCheck>("/api/workspace/connect/check", { method: "POST", body: input }),
  configureGateway: (input) => request("/api/workspace/gateway", { method: "POST", body: input }),
  checkGateway: () => request("/api/workspace/gateway/check", { method: "POST" }),
  listJobs: () => request<{ items: ResumeScreeningJob[] }>("/api/workspace/jobs"),
  getJob: (id) => request<ResumeScreeningJob>(`/api/workspace/jobs/${encodeURIComponent(id)}`),
  cancelJob: (id) => request<ResumeScreeningJob>(`/api/workspace/jobs/${encodeURIComponent(id)}/cancel`, { method: "POST" }),
  retryJob: (id) => request<ResumeScreeningJob>(`/api/workspace/jobs/${encodeURIComponent(id)}/retry`, { method: "POST" }),
  getChat: () => request<ChatSnapshot>("/api/workspace/chat"),
  search:query=>request<{items:Hit[]}>("/api/workspace/search",{method:"POST",body:{query}}),
  history: query => request<{items:Conversation[]}>("/api/workspace/chat/history", {method:"POST",body:{query}}),
  manageChat: input => request<ChatSnapshot>("/api/workspace/chat/manage", {method:"POST",body:input}),
  sendChat: (input) => request<ResumeScreeningChatResponse>("/api/workspace/chat", { method: "POST", body: input }),
  listOutbox: () => request<{ items: OutboxRecord[] }>("/api/workspace/outbox"),
  getOutbox: (id) => request<OutboxRecord>(`/api/workspace/outbox/${encodeURIComponent(id)}`),
  updateOutbox: (id, input) => request<OutboxRecord>(`/api/workspace/outbox/${encodeURIComponent(id)}`, { method: "PATCH", body: input }),
  sendOutbox: (id, input) => request<OutboxRecord>(`/api/workspace/outbox/${encodeURIComponent(id)}/send`, { method: "POST", body: input }),
  getFullMessage: (jobId, resultId) => request<ResumeScreeningFullMessage>(messagePath(jobId,resultId)),
});

export const resumeScreeningApi = workspaceApi(request);

async function request<T = unknown>(
  path: string,
  options: { method?: string; body?: unknown } = {},
  session?: HostedSession,
): Promise<T> {
  const init: RequestInit = {
    method: options.method ?? "GET",
    credentials: "same-origin",
    cache: "no-store",
    headers: options.body === undefined ? { Accept: "application/json" } : {
      Accept: "application/json",
      "Content-Type": "application/json",
    },
    ...(options.body === undefined ? {} : { body: JSON.stringify(options.body) }),
  };
  const response = session ? await hostedFetch(path, init, session) : await fetch(path, init);
  if (response.status === 401) throw new ResumeScreeningRequestError(response.status);
  if (!response.ok) {
    let code: string | null = null;
    try {
      const payload: unknown = await response.json();
      if (payload && typeof payload === "object" && "code" in payload && typeof payload.code === "string") code = payload.code;
      else if (session && payload && typeof payload === "object" && "detail" in payload &&
        typeof payload.detail === "string" && /^[a-z][a-z0-9_]{1,72}$/.test(payload.detail)) code = payload.detail;
    } catch {
      // The interface returns a safe generic error below; response bodies are never rendered directly.
    }
    throw new ResumeScreeningRequestError(response.status, code);
  }
  if (response.status === 204) return undefined as T;
  return await response.json() as T;
}

const RESULT_GROUPS = [
  "优先沟通",
  "薪资需要协商",
  "成本经验待确认",
  "薪资或工作形式待确认",
  "居住区待确认",
  "薪资高于预算",
  "现居地与条件不同",
  "其他邮件",
  "读取或分析待重试",
] as const;
const RESULT_GROUP_ORDER = new Map<string, number>(RESULT_GROUPS.map((group, index) => [group, index]));
const RESULTS_PER_PAGE = 20;

const ACTIVE_STATUSES = new Set<ResumeScreeningJobStatus>(["queued", "running"]);

export interface ResumeScreeningWorkspaceProps {
  client?: ResumeScreeningClient;
  className?: string;
}

export function ResumeScreeningWorkspace(props: ResumeScreeningWorkspaceProps) {
  const workspace = <AccountWorkspace {...props} />;
  return <WorkspaceAppearanceProvider>
    {isHosted() ? <HostedGate>{workspace}</HostedGate> : workspace}
  </WorkspaceAppearanceProvider>;
}

function AccountWorkspace(props: ResumeScreeningWorkspaceProps) {
  // Keep account-specific state and pending responses in the old component tree.
  const [accountVersion, setAccountVersion] = useState(0);
  const session = useHostedSession();
  const client = useMemo(() => session
    ? workspaceApi((path, options) => request(path, options, session)) : props.client, [session, props.client]);
  return <WorkspaceContent {...props} client={client} key={accountVersion} afterSwitch={accountVersion > 0}
    onSwitch={() => setAccountVersion(version => version + 1)} />;
}

function WorkspaceContent({ client = resumeScreeningApi, className = "", afterSwitch, onSwitch }:
  ResumeScreeningWorkspaceProps & { afterSwitch: boolean; onSwitch: () => void }) {
  const hosted = useHostedSession();
  const [sessionState, setSessionState] = useState<"loading" | "ready" | "unauthenticated" | "failed">("loading");
  const [status, setStatus] = useState<ResumeScreeningStatus | null>(null);
  const [jobs, setJobs] = useState<ResumeScreeningJob[]>([]);
  const [selectedJob, setSelectedJob] = useState<ResumeScreeningJob | null>(null);
  const [workspaceBusy, setBusy] = useState(false);
  const [outboxGuard, setOutboxGuard] = useState<OutboxGuard>(null);
  const editing = outboxGuard === "dirty" || outboxGuard === "working";
  const busy = workspaceBusy || editing;
  const [pageError, setPageError] = useState("");
  const [actionNotice, setActionNotice] = useState("");
  const [chatMessages, replaceMessages] = useState<ResumeScreeningChatMessage[]>([]);
  const [personalRefresh, refreshPersonal] = useState(0);
  function setChatMessages(messages:ResumeScreeningChatMessage[]) {
    replaceMessages(messages);
    refreshPersonal(n=>n+1);
  }
  const [outboxRecords, setOutboxRecords] = useState<OutboxRecord[]>([]);
  const [mailIds, selectMailIds] = useState<string[]>([]);
  const [detached, detach] = useState(false);
  const [mailboxVersion, setMailboxVersion] = useState(0);
  const [selectedOutbox, setSelectedOutbox] = useState<OutboxRecord | null>(null);
  const [outboxLoading, setOutboxLoading] = useState(true);
  const [outboxError, setOutboxError] = useState("");
  const [folded,fold]=useState(false);
  const [width,resize]=useState<number>();
  const [jump,jumpTo]=useState<{id:string}>();
  const [reference,refer]=useState<Focus>();
  const [evidence,cite]=useState<string>();
  const positions=useRef(new Map<string,number>());
  const [assistantTab,setAssistantTab]=useState(0);
  const [workspaceView, setWorkspaceView] = useState<WorkspaceView>("screening");
  const [organizationId,setOrganizationId]=useState("");
  const [organizationNotice,setOrganizationNotice]=useState<{id:string;text:string}>();
  const [projectCode, setProjectCode] = useState("");
  const [period, setPeriod] = useState<Period>("week");
  const [projectRefresh, refreshProjects] = useState(0);
  const [requestedTab, requestTab] = useState<TrackerTab | undefined>(() => {
    const params = typeof window !== "undefined" ? new URLSearchParams(window.location.search) : null;
    const tab = params?.get("tab");
    return tab === "calendar" || tab === "tasks" ? tab : undefined;
  });
  const [draft,updateDraft]=useState<ChatDraft>({text:"",unsent:[]});
  const chatDraft=draft.text;
  const setChatDraft=(text:string)=>updateDraft(prev=>({...prev,text}));
  const [thread,setThread] = useState<Conversation>();
  const [showHistory,setShowHistory] = useState(false);
  const [awayFromEnd,setAwayFromEnd] = useState(false);
  const drafts = useRef(new Map<string,ChatDraft>());
  const composer = useRef<HTMLTextAreaElement>(null);
  const results = useRef<HTMLElement>(null);
  const showHistoryError = useCallback((e:unknown)=>{
    if (isUnauthorized(e)) setSessionState("unauthenticated");
  },[]);
  const [pendingMessage,setPendingMessage]=useState("");
  const [resuming,setResuming]=useState(false);
  const chatLoading=!!pendingMessage;
  const [review,setReview]=useState<ChatReview>();
  const reviewId=review?.id;
  const redirectRun=useRef<string|undefined>(undefined);
  useEffect(()=>{
    const request=client.workspace;
    if(!request||!reviewId||review?.stopping)return;
    let active=true;
    let polling=false;
    let after:number|undefined;
    let wake:number|undefined;
    const poll=async()=>{
      if(!active||polling)return;
      window.clearTimeout(wake);
      polling=true;
      try {
        const cursor=after===undefined?"":"?after="+after;
        const data=await request<ReviewProgress>(`/chat/review/${reviewId}/status${cursor}`,{method:"POST",body:{}});
        if(!active)return;
        after=data.revision;
        setReview(current=>{
          if(current?.id!==reviewId||current.stopping)return current;
          if(!data.running)return {id:reviewId,stopping:!!current.draftId};
          const status=data.stage?data.stage+(data.total?" · "+data.done+"/"+data.total:""):current.status;
          const draftId=data.draft_id||undefined;
          return {id:reviewId,status,draftId,activity:data.activity,generated:data.generated,committing:data.committing,
            temporary:draftId?undefined:data.draft_preview,
            preview:draftId===current.draftId?current.preview:undefined,
            collapsed:draftId===current.draftId&&current.collapsed};
        });
        // The native status request waits for a new event. Keep a single
        // listener and coalesce token bursts before requesting another view.
        if(after!==undefined)wake=window.setTimeout(poll,100);
      }catch(error){
        if(active&&isUnauthorized(error)){
          setReview(current=>current?.id===reviewId?undefined:current);
          showHistoryError(error);
        }
      }
      finally {polling=false}
    };
    const timer=window.setInterval(poll,500);
    return ()=>{active=false;window.clearInterval(timer);window.clearTimeout(wake)};
  },[reviewId,review?.stopping,client,showHistoryError]);
  const previewId=review?.draftId;
  useEffect(()=>{
    if(!reviewId||!previewId||review?.preview)return;
    let active=true;
    const show=(preview:ChatReview["preview"])=>{
      if(active)setReview(current=>current?.id===reviewId&&current.draftId===previewId?{...current,preview}:current);
    };
    void client.getOutbox(previewId).then(record=>{
      show(record.id===previewId&&record.status==="draft"?record:"error");
    }).catch(error=>{
      if(active)showHistoryError(error);
      show("error");
    });
    return ()=>{active=false};
  },[reviewId,previewId,review?.preview,client,showHistoryError]);
  async function stopReview(redirect=false){
    if(!reviewId||!client.workspace||review?.stopping||review?.draftId||review?.committing)return;
    redirectRun.current=redirect?reviewId:undefined;
    setReview({id:reviewId,status:"正在请求停止分析…",stopping:true});
    try{
      const result=await client.workspace<{running:boolean}>(`/chat/review/${reviewId}/cancel`,{method:"POST",body:{}});
      // Only the chat response can confirm cancellation. A late reply belongs to its own run.
      setReview(current=>current?.id!==reviewId?current:{
        id:reviewId,stopping:result.running,
        status:result.running?"已请求停止分析，正在等待结果…":"当前无法停止分析，正在等待结果…",
      });
    }catch{
      setReview(current=>current?.id===reviewId?{id:reviewId,status:"未能停止分析，请重试。"}:current);
    }
  }
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [readingExpanded, setReadingExpanded] = useState(false);
  const [emailView, setEmailView] = useState<{ jobId: string; resultId: string; state: "loading" | "ready" | "failed"; message?: ResumeScreeningFullMessage } | null>(null);
  const [gatewayBaseUrl, setGatewayBaseUrl] = useState("");
  const [gatewayModel, setGatewayModel] = useState("");
  const [gatewayApiKey, setGatewayApiKey] = useState("");
  const [query, setQuery] = useState("");
  const [groupFilter, setGroupFilter] = useState("全部分组");
  const [resultPage, setResultPage] = useState(1);
  const chatLog = useRef<HTMLDivElement>(null);
  const beforeReading = useRef<number | null>(null);
  const jobRequest = useRef(0);
  const bootRequest = useRef(0);
  const emailRequest = useRef(0);
  const outboxListRequest = useRef(0);
  const outboxSelectionRequest = useRef(0);
  const workspaceViewInitialized = useRef(false);
  const focusReport = !!client.projects && typeof window !== "undefined"
    && new URLSearchParams(window.location.search).get("report") === "projects";

  const refreshOutboxList = useCallback(async () => {
    const requestId = ++outboxListRequest.current;
    setOutboxLoading(true);
    try {
      const response = await client.listOutbox();
      if (requestId !== outboxListRequest.current) return;
      const ordered = [...response.items].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
      setOutboxRecords(ordered);
      setOutboxError("");
    } catch (error) {
      if (requestId !== outboxListRequest.current) return;
      if (isUnauthorized(error)) setSessionState("unauthenticated");
      setOutboxError("暂时无法读取邮件记录。页面保留最近一次已确认的信息，请稍后刷新。");
    } finally {
      if (requestId === outboxListRequest.current) setOutboxLoading(false);
    }
  }, [client]);

  const syncOutboxRecord = useCallback((record: OutboxRecord) => {
    setSelectedOutbox(record);
    setOutboxRecords((current) => replaceOutboxRecord(current, record));
  }, []);

  const refreshDashboard = async (preferredJobId?: string | null): Promise<ResumeScreeningStatus | null> => {
    const requestId = ++bootRequest.current;
    setPageError("");
    try {
      const [nextStatus, jobsResponse, chatResponse, outboxResult] = await Promise.all([
        client.getStatus(),
        client.listJobs(),
        client.getChat(),
        client.listOutbox().then((value) => ({ ok: true as const, value })).catch((error: unknown) => ({ ok: false as const, error })),
      ]);
      if (requestId !== bootRequest.current) return null;
      const orderedJobs = [...jobsResponse.items].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
      setStatus(nextStatus);
      setJobs(orderedJobs);
      setChatMessages(chatResponse.messages);
      setThread(chatResponse.conversation);
      if (thread && thread.id!==chatResponse.conversation?.id) {
        setShowHistory(false);
        updateDraft({text:"",unsent:[]});
        drafts.current.clear();
        workspaceViewInitialized.current = false;
        setSelectedOutbox(null);
      }
      const orderedOutbox = outboxResult.ok
        ? [...outboxResult.value.items].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
        : outboxRecords;
      if (outboxResult.ok) {
        setOutboxRecords(orderedOutbox);
        setOutboxError("");
      } else {
        if (isUnauthorized(outboxResult.error)) setSessionState("unauthenticated");
        setOutboxError("暂时无法读取邮件记录。页面保留最近一次已确认的信息，请稍后刷新。");
      }
      setOutboxLoading(false);
      setGatewayBaseUrl(nextStatus.gateway.base_url ?? "");
      setGatewayModel(nextStatus.gateway.model ?? "");
      setSessionState("ready");
      if (!workspaceViewInitialized.current) {
        workspaceViewInitialized.current = true;
        const initialView = focusReport ? "projects" : chatResponse.view ?? (outboxResult.ok ? (orderedOutbox.length ? "outbox" : "screening") : "outbox");
        setWorkspaceView(initialView);
        setOrganizationId(chatResponse.organize_id ?? "");
        if (initialView==="projects" && !focusReport) {
          setProjectCode(chatResponse.project_code ?? "");
          requestTab(chatResponse.project_tab);
          setPeriod(chatResponse.period ?? "week");
        }
        if (initialView === "outbox") {
          const requestedId = chatResponse.outbox_id ?? (chatResponse.conversation?.isolated ? null : orderedOutbox[0]?.id);
          if (requestedId) {
            const cachedRecord = orderedOutbox.find((record) => record.id === requestedId);
            if (cachedRecord) setSelectedOutbox(cachedRecord);
            else {
              try {
                const record = await client.getOutbox(requestedId);
                if (requestId !== bootRequest.current) return null;
                setSelectedOutbox(record);
                setOutboxRecords((current) => replaceOutboxRecord(current, record));
              } catch (error) {
                if (requestId !== bootRequest.current) return null;
                if (isUnauthorized(error)) setSessionState("unauthenticated");
                setOutboxError("无法读取最近一封邮件。请刷新邮件记录后重试。");
              }
            }
          }
        }
      }
      const linkedJobId = orderedJobs.find(job => job.id === chatResponse.job_id)?.id;
      const selectedId = preferredJobId ?? (chatResponse.view==="organize" ? null : linkedJobId ?? (chatResponse.conversation?.isolated ? null : nextStatus.active_job_id ?? orderedJobs[0]?.id));
      if (!selectedId) {
        setSelectedJob(null);
        return nextStatus;
      }
      const nextJob = await client.getJob(selectedId);
      if (requestId !== bootRequest.current) return null;
      setSelectedJob(nextJob);
      return nextStatus;
    } catch (error) {
      if (requestId !== bootRequest.current) return null;
      if (isUnauthorized(error)) {
        setSessionState("unauthenticated");
        setStatus(null);
        return null;
      }
      setSessionState("failed");
      setPageError(hosted ? "暂时无法连接邮件服务，请稍后重试。" : "暂时无法连接邮件服务。请确认 MailHub 本地服务正在运行，然后重试。");
      return null;
    }
  };

  const loadFullMessage = async (jobId: string, resultId: string) => {
    const requestId = ++emailRequest.current;
    detach(false);
    setEmailView({ jobId, resultId, state: "loading" });
    try {
      const project = jobId.startsWith("project:") ? jobId.slice(8) : "";
      const message = project && client.projects
        ? await client.projects<ResumeScreeningFullMessage>("/" + encodeURIComponent(project) + "/sources/" + encodeURIComponent(resultId))
        : await client.getFullMessage(jobId, resultId);
      if (requestId === emailRequest.current) setEmailView({ jobId, resultId, state: "ready", message });
    } catch (error) {
      if (requestId !== emailRequest.current) return;
      if (isUnauthorized(error)) setSessionState("unauthenticated");
      setEmailView({ jobId, resultId, state: "failed" });
    }
  };

  const syncEmailViewFromLocation = () => {
    const params = new URLSearchParams(window.location.search);
    const jobId = params.get("email_job");
    const resultId = params.get("email_result");
    if (jobId && resultId) {
      if (jobId === "mailbox" && client.workspace) {
        setWorkspaceView("mailbox");
      } else if (jobId.startsWith("organize:") && client.organize) {
        setWorkspaceView("organize");
        setOrganizationId(jobId.slice(9));
      } else if (jobId.startsWith("project:") && client.projects) {
        setWorkspaceView("projects");
        if (jobId !== "project:discovery") setProjectCode(jobId.slice(8));
      }
      void loadFullMessage(jobId, resultId);
    }
    else {
      emailRequest.current += 1;
      setEmailView(null);
    }
  };

  const openFullMessage = (jobId: string, resultId: string) => {
    if(client.workspace && !focusReport) {
      setShowHistory(false);
      if(!readingExpanded) fold(false);
    }
    if(jobId==="project:discovery"&&personal.data?.tracking_scope) {
      const group=personal.data.projects.find(g=>g.sources.some(s=>s.id===resultId));
      const source=group?.sources.find(s=>s.id===resultId);
      if(group&&source)refer({scope:personal.data.tracking_scope,group:group.id,source:resultId,label:source.subject||group.name});
    }
    beforeReading.current = results.current?.scrollTop ?? 0;
    const params = new URLSearchParams(window.location.search);
    params.set("email_job", jobId);
    params.set("email_result", resultId);
    window.history.pushState({ resumeEmail: true }, "", `${window.location.pathname}?${params.toString()}`);
    if (document.scrollingElement) document.scrollingElement.scrollTop = 0;
    void loadFullMessage(jobId, resultId);
  };

  const openChatSource = (source: MailSource) => {
    if (source.origin === "mailbox" && workspaceView !== "mailbox") switchView("mailbox");
    openFullMessage(source.origin, source.id);
  };

  const clearFullMessage = () => {
    beforeReading.current = null;
    emailRequest.current += 1;
    const params = new URLSearchParams(window.location.search);
    params.delete("email_job");
    params.delete("email_result");
    const queryString = params.toString();
    window.history.replaceState(null, "", `${window.location.pathname}${queryString ? `?${queryString}` : ""}`);
    setEmailView(null);
    setReadingExpanded(false);
  };

  const closeFullMessage = () => {
    setReadingExpanded(false);
    if (window.history.state && typeof window.history.state === "object" && "resumeEmail" in window.history.state) {
      window.history.back();
    } else {
      const params = new URLSearchParams(window.location.search);
      params.delete("email_job");
      params.delete("email_result");
      const queryString = params.toString();
      window.history.replaceState(null, "", `${window.location.pathname}${queryString ? `?${queryString}` : ""}`);
      setEmailView(null);
    }
  };

  useEffect(() => {
    let alive = true;
    const token = hosted ? null : readSessionTokenFromFragment();
    if (token) removeFragmentFromAddressBar();
    void (async () => {
      if (token) {
        try {
          await client.createSession(token);
        } catch (error) {
          if (!alive) return;
          setSessionState(isUnauthorized(error) ? "unauthenticated" : "failed");
          setPageError(isUnauthorized(error) ? "登录链接已失效，请从 MailHub 本地启动器重新打开工作台。" : "暂时无法建立本机登录状态，请稍后重试。");
          return;
        }
      }
      if (alive) {
        const initialEmailJob = new URLSearchParams(window.location.search).get("email_job");
        const nextStatus = await refreshDashboard(initialEmailJob==="mailbox" || initialEmailJob?.startsWith("project:") || initialEmailJob?.startsWith("organize:") ? null : initialEmailJob);
        if (alive && nextStatus) {
          syncEmailViewFromLocation();
          if (afterSwitch) {
            setSettingsOpen(true);
            setActionNotice(mailboxNotice(nextStatus));
          }
        }
      }
    })();
    return () => {
      alive = false;
      bootRequest.current += 1;
    };
    // The supplied client is a host singleton; reinitializing on each render would repeat the login exchange.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client]);

  useEffect(() => {
    const handlePopState = () => {
      if (editing) clearFullMessage();
      else syncEmailViewFromLocation();
    };
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, [client, editing]);

  useEffect(() => {
    if (!editing) return;
    ++jobRequest.current;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [editing]);

  useEffect(() => {
    if (!settingsOpen) return undefined;
    const dialog = document.querySelector<HTMLElement>(".resume-screening__settings-dialog");
    const previouslyFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const focusable = () => Array.from(dialog?.querySelectorAll<HTMLElement>("button:not(:disabled), input:not(:disabled), summary, [href]") ?? [])
      .filter((element) => !element.closest("details:not([open])"));
    const closeButton = dialog?.querySelector<HTMLElement>(".resume-screening__icon-button");
    closeButton?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        setSettingsOpen(false);
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusable();
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first?.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      previouslyFocused?.focus();
    };
  }, [settingsOpen]);

  const jumpToLatest = () => {
    const log = chatLog.current;
    if (log) log.scrollTop = log.scrollHeight;
    setAwayFromEnd(false);
  };
  useEffect(()=>{
    if(!awayFromEnd&&(review?.draftId||review?.temporary||review?.activity?.length))jumpToLatest();
  },[review?.draftId,review?.preview,review?.temporary,review?.activity?.length]);
  useEffect(() => {
    const log = chatLog.current;
    const latest = log?.lastElementChild;
    if (log && latest && !chatLoading && chatMessages.at(-1)?.role==="assistant" && latest.clientHeight > log.clientHeight) {
      log.scrollTop += latest.getBoundingClientRect().top - log.getBoundingClientRect().top - 8;
      return;
    }
    jumpToLatest();
  }, [chatMessages, chatLoading, showHistory, sessionState, folded]);
  useEffect(()=>{
    if (results.current) results.current.scrollTop=positions.current.get(thread?.id+":"+workspaceView)??0;
  },[workspaceView,thread?.id,organizationId]);
  const readingMail = !!emailView;
  useEffect(() => {
    if (results.current && beforeReading.current !== null) {
      results.current.scrollTop = readingMail ? 0 : beforeReading.current;
      if (!readingMail) beforeReading.current = null;
    }
  }, [readingMail]);
  useEffect(() => { setResultPage(1); }, [selectedJob?.id, groupFilter, query]);

  useEffect(() => {
    const job = selectedJob;
    if (!job || !ACTIVE_STATUSES.has(job.status)) return undefined;
    let alive = true;
    const timer = window.setInterval(() => {
      void client.getJob(job.id).then((nextJob) => {
        if (alive) {
          setSelectedJob(nextJob);
          setJobs((current) => replaceJob(current, nextJob));
          setActionNotice("");
          if (!ACTIVE_STATUSES.has(nextJob.status)) {
            void client.getStatus().then(setStatus).catch((error: unknown) => {
              if (alive && isUnauthorized(error)) setSessionState("unauthenticated");
            });
          }
        }
      }).catch((error: unknown) => {
        if (!alive) return;
        if (isUnauthorized(error)) setSessionState("unauthenticated");
        else setActionNotice("暂时无法更新筛选进度；页面保留最近一次已确认的状态。");
      });
    }, 1_500);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [client, selectedJob?.id, selectedJob?.status]);

  const visibleResults = useMemo(() => {
    const normalizedQuery = query.trim().toLocaleLowerCase("zh-CN");
    return (selectedJob?.results ?? []).filter((result) => {
      if (groupFilter !== "全部分组" && result.group !== groupFilter) return false;
      if (!normalizedQuery) return true;
      return [result.name, result.residence, result.group, result.source.subject, result.salary_evidence, result.cost_evidence]
        .some((value) => value.toLocaleLowerCase("zh-CN").includes(normalizedQuery));
    });
  }, [groupFilter, query, selectedJob]);
  const orderedResults = useMemo(() => visibleResults
    .map((result, index) => ({ result, index }))
    .sort((a, b) => (RESULT_GROUP_ORDER.get(a.result.group) ?? RESULT_GROUPS.length) - (RESULT_GROUP_ORDER.get(b.result.group) ?? RESULT_GROUPS.length) || a.index - b.index)
    .map(({ result }) => result), [visibleResults]);

  const selectJob = async (id: string) => {
    const requestId = ++jobRequest.current;
    setActionNotice("");
    try {
      const nextJob = await client.getJob(id);
      if (requestId === jobRequest.current) {
        setSelectedJob(nextJob);
        setWorkspaceView("screening");
        clearFullMessage();
      }
    } catch (error) {
      if (requestId === jobRequest.current) {
        if (isUnauthorized(error)) setSessionState("unauthenticated");
        else setActionNotice("无法读取这次筛选记录，请刷新后重试。");
      }
    }
  };

  const selectOutbox = async (id: string) => {
    const requestId = ++outboxSelectionRequest.current;
    clearFullMessage();
    setWorkspaceView("outbox");
    setSelectedOutbox(null);
    setOutboxLoading(true);
    setOutboxError("");
    try {
      const nextRecord = await client.getOutbox(id);
      if (requestId !== outboxSelectionRequest.current) return;
      syncOutboxRecord(nextRecord);
    } catch (error) {
      if (requestId !== outboxSelectionRequest.current) return;
      if (isUnauthorized(error)) setSessionState("unauthenticated");
      setOutboxError("无法读取这封邮件。请刷新记录后重试。");
    } finally {
      if (requestId === outboxSelectionRequest.current) setOutboxLoading(false);
    }
  };

  const handleOutboxUnauthorized = useCallback(() => setSessionState("unauthenticated"), []);

  const submitMailbox = async (input: MailboxInput, checkOnly: boolean) => {
    if (busy || status?.active_job_id) return;
    setBusy(true);
    setPageError("");
    setActionNotice("");
    try {
      if (checkOnly) return await client.checkMailbox?.(input);
      const saved = await client.connectMailbox(input) as Partial<ResumeScreeningAccount> | undefined;
      const previous = status?.account;
      if (!previous?.connected || input.email_address.toLowerCase() !== previous.email_address?.toLowerCase()
        || saved?.imap_host !== previous.imap_host || saved?.imap_port !== previous.imap_port) {
        clearFullMessage();
        onSwitch();
        return;
      }
      if (emailView) clearFullMessage();
      selectMailIds([]);
      setMailboxVersion(v=>v+1);
      const nextStatus = await refreshDashboard(selectedJob?.id);
      setActionNotice(mailboxNotice(nextStatus));
    } catch (error) {
      showActionError(error, setActionNotice, setSessionState, "邮箱未能连接。请检查邮箱地址和授权码后重试。");
    } finally {
      setBusy(false);
    }
  };

  const submitGateway = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBusy(true);
    setActionNotice("");
    try {
      await client.configureGateway({
        base_url: gatewayBaseUrl.trim(),
        model: gatewayModel.trim(),
        api_key: gatewayApiKey,
      });
      setGatewayApiKey("");
      try {
        const check = await client.checkGateway();
        const nextStatus = await refreshDashboard(selectedJob?.id);
        setActionNotice(nextStatus?.gateway.status === "ready" || gatewayResponseReady(check)
          ? "AI 服务配置已保存并通过连接检查。"
          : "AI 服务配置已保存，但连接检查未通过。请检查地址、模型和密钥后重试。");
      } catch (error) {
        await refreshDashboard(selectedJob?.id);
        showActionError(error, setActionNotice, setSessionState, "配置已保存，但连接检查未通过。请检查地址、模型和密钥后重试。");
      }
    } catch (error) {
      setGatewayApiKey("");
      showActionError(error, setActionNotice, setSessionState, "AI 服务配置未能保存。请检查填写内容后重试。");
    } finally {
      setBusy(false);
    }
  };

  const checkSavedGateway = async () => {
    if (hasActiveJob) return;
    setBusy(true);
    setActionNotice("");
    try {
      const check = await client.checkGateway();
      const nextStatus = await refreshDashboard(selectedJob?.id);
      setActionNotice(nextStatus?.gateway.status === "ready" || gatewayResponseReady(check)
        ? "AI 服务连接检查已通过。"
        : hosted ? "AI 服务仍未就绪。请检查工作台设置后重试。" : "AI 服务仍未就绪。请检查本机 AI 服务配置后重试。");
    } catch (error) {
      showActionError(error, setActionNotice, setSessionState, hosted ? "连接检查未通过。请检查工作台设置后重试。" : "连接检查未通过。请检查本机 AI 服务配置后重试。");
      await refreshDashboard(selectedJob?.id);
    } finally {
      setBusy(false);
    }
  };

  function focusComposer() {
    requestAnimationFrame(()=>composer.current?.focus({preventScroll:true}));
  }

  function closeHistory() {
    setShowHistory(false);
    focusComposer();
  }

  const manageConversation = async (command:ThreadCommand): Promise<boolean> => {
    if (!thread || !client.manageChat || busy) return false;
    setBusy(true);
    setActionNotice("");
    try {
      const hasDraft=!!chatDraft.trim()||!!draft.unsent.length;
      const next = await client.manageChat({...command, current:thread.id, keep_empty:hasDraft});
      if (!next.conversation) throw new Error("chat_unavailable");
      const changed = thread.id !== next.conversation.id;
      if (changed) {
        if (hasDraft && command.action!=="delete") drafts.current.set(thread.id,draft);
        else drafts.current.delete(thread.id);
        updateDraft(drafts.current.get(next.conversation.id) ?? {text:"",unsent:[]});
      }
      if (command.action==="delete" && command.target) drafts.current.delete(command.target);
      setThread(next.conversation);
      setChatMessages(next.messages);
      if (changed || command.action==="open" || command.action==="view") {
        ++jobRequest.current;
        ++outboxSelectionRequest.current;
        setOutboxLoading(false);
        setOutboxError("");
        clearFullMessage();
        setQuery("");
        setGroupFilter("全部分组");
        setSelectedJob(null);
        setSelectedOutbox(null);
        const view = next.view ?? command.view ?? workspaceView;
        setWorkspaceView(view);
        setOrganizationId(next.organize_id ?? "");
        setProjectCode(next.project_code ?? "");
        requestTab(next.project_tab);
        setPeriod(next.period ?? "week");
        if (view==="projects") refreshProjects(n=>n+1);
        if (view==="screening") {
          const id=next.job_id ?? (command.action==="view" ? jobs[0]?.id : undefined);
          if (id) await selectJob(id);
        }
        if (view==="outbox" && next.outbox_id) await selectOutbox(next.outbox_id);
      }
      if (["view","new","clear","open"].includes(command.action)) closeHistory();
      return true;
    } catch (error) {
      showActionError(error,setActionNotice,setSessionState,hosted ? "未能更新对话，请稍后重试。" : "未能更新对话，请检查本机服务后重试。");
      return false;
    } finally {
      setBusy(false);
    }
  };

  function ask(focus:Focus,prompt?:string) {
    fold(false);refer(focus);
    cite(undefined);
    if(prompt&&!chatDraft.trim())setChatDraft(prompt);
    setShowHistory(false);
    focusComposer();
  }
  useEffect(()=>{refer(undefined);cite(undefined);selectMailIds([]);detach(false)},[thread?.id,status?.account?.email_address]);
  useEffect(()=>{if(workspaceView!=="mailbox")selectMailIds([])},[workspaceView]);
  const focusedMail: FocusedMail | undefined = client.workspace && !focusReport
    ? emailView ? emailView.state==="ready" && !detached ? {origin:emailView.jobId,ids:[emailView.resultId]} : undefined
      : workspaceView==="mailbox" && mailIds.length ? {origin:"mailbox",ids:mailIds} : undefined
    : undefined;
  const canDraftOriginal = focusedMail?.ids.length===1 && (!focusedMail.origin.startsWith("project:") || focusedMail.origin==="project:discovery");
  const mailLabel = emailView ? "正在阅读 · "+(emailView.message?.subject || "无主题") : "已选 "+mailIds.length+" 封邮件";
  const quickMail = (action: MailAction) => {
    if (!focusedMail || busy) return;
    closeHistory();
    fold(false);
    setReadingExpanded(false);
    void sendScreeningRequest(undefined,action);
  };
  function chooseHit(hit:Hit) {
    if (busy) return;
    if(hit.origin==="mailbox"){switchView("mailbox");openFullMessage("mailbox",hit.id);return;}
    if(hit.kind==="对话"){fold(false);void manageConversation({action:"open",target:hit.id});return;}
    if(hit.kind==="发件"){switchView("outbox");void selectOutbox(hit.id);return;}
    switchView("projects");
    if(hit.kind==="项目"){
      jumpTo({id:hit.id});requestTab("summary");refreshProjects(n=>n+1);
    }else openFullMessage("project:discovery",hit.id);
  }
  function switchView(view: WorkspaceView) {
    if (busy) return;
    if(view===workspaceView&&!emailView)return;
    positions.current.set(thread?.id+":"+workspaceView,beforeReading.current??results.current?.scrollTop??0);
    beforeReading.current=null;
    setShowHistory(false);
    clearFullMessage();
    setWorkspaceView(view);
    if(view!=="projects"&&view!=="assistant") refer(undefined);
  }

  async function resumeRead(message:ResumeScreeningChatMessage) {
    if (busy || !client.workspace || !thread || !message.read_resume || !message.run_id ||
        message !== chatMessages.at(-1) || message.role !== "assistant") return;
    setBusy(true);
    setResuming(true);
    setActionNotice("");
    try {
      if (message.read_resume.expires_at * 1000 <= Date.now()) throw new Error("expired");
      const next=await client.workspace<ChatSnapshot>("/chat",{method:"POST",body:{
        control:"resume",conversation_id:thread.id,run_id:message.run_id,
        request_id:newRunId(),revision:message.read_resume.revision,
      }});
      if (next.conversation?.id!==thread.id || next.messages.at(-1)?.id!==message.id) throw new Error("changed");
      setThread(next.conversation);
      setChatMessages(next.messages);
    } catch (error) {
      // A lost response may follow a committed answer. Read back without submitting again.
      try {
        const current=await client.getChat();
        if(current.conversation?.id===thread.id) {
          setThread(current.conversation);
          setChatMessages(current.messages);
          if(current.messages.at(-1)?.id===message.id && current.messages.at(-1)?.content!==message.content) return;
        }
      } catch { /* Keep the original answer visible. */ }
      showActionError(error,setActionNotice,setSessionState,"未能恢复这次查询。请核对当前对话后重新提问。");
    } finally {
      setResuming(false);
      setBusy(false);
    }
  }

  async function resolvePlan(messageId:string, action:"apply"|"dismiss", index?:number) {
    if(busy || !client.workspace)return;
    setBusy(true);
    try{
      const snapshot=await client.workspace<ChatSnapshot>(`/chat/plan/${messageId}/${action}`+(index===undefined?"":"?index="+index),{method:"POST",body:{}});
      setChatMessages(snapshot.messages);
      if(action==="apply")refreshProjects(n=>n+1);
    }catch(error){showActionError(error,setActionNotice,setSessionState,"项目或对话状态有变化，请稍后重试。");}
    finally{setBusy(false);}
  }
  const sendScreeningRequest = async (event?: FormEvent<HTMLFormElement>, action?: MailAction) => {
    event?.preventDefault();
    const message = action==="reply" ? "创建回复草稿" : action==="forward" ? "创建转发草稿" :
      action==="summary" ? "总结所选邮件和可读附件，梳理关键事实、待办与期限。" : chatDraft.trim();
    if (!message || busy || (!action && chatDraft.length>2000)) return;
    setBusy(true);
    setPendingMessage(pendingPreview(message));
    if(!action) {
      setChatDraft("");
      focusComposer();
    }
    const restoreDraft=()=>{
      if(!action)updateDraft(prev=>prev.text
        ? {...prev,unsent:[chatDraft,...prev.unsent]}
        : {...prev,text:chatDraft});
    };
    setActionNotice("");
    try {
      const context: ResumeScreeningChatContext | undefined = focusedMail
        ? {view:workspaceView,mail:{...focusedMail,...(action ? {action} : {})}}
        : reference && (workspaceView==="projects"||workspaceView==="assistant")
        ? {scope:reference.scope,group:reference.group,source:reference.source,task:reference.task,view:workspaceView}
        : workspaceView === "organize"
        ? {mode:"organize", ...(organizationId ? {organize_id:organizationId} : {})}
        : workspaceView === "outbox" && !emailView && selectedOutbox
        ? { outbox_id: selectedOutbox.id, ...(outboxGuard === "uncertain" ? {} : { outbox_revision: selectedOutbox.revision }) }
        : workspaceView === "screening" && selectedJob
          ? { job_id: selectedJob.id }
          : workspaceView === "projects" && projectCode ? {project_code: projectCode} : undefined;
      if(context?.mail && (!action || action==="summary")){
        context.mail.request_id=crypto.randomUUID().replaceAll("-","");
      }
      const runId=client.workspace&&!context?.mail ? newRunId() : undefined;
      const id=context?.mail?.request_id??runId;
      if(id)setReview({id});
      const response = await client.sendChat({
        message, ...(runId ? {run_id:runId} : {}),
        ...(thread ? {context:{...context,view:workspaceView},conversation_id:thread.id} : context ? {context} : {}),
      });
      if(response.frontdesk==="cancelled"&&!response.outbox){
        if(id&&redirectRun.current===id){
          updateDraft(prev=>({...prev,text:prev.text.trim()?message+"\n\n补充要求："+prev.text:message}));
          setActionNotice("已停止。请核对修改后的要求，再发送。");
          focusComposer();
          return;
        }
        restoreDraft();
        setActionNotice(context?.mail?.request_id?"已停止分析。已完成的批次可在重试时复用。":"已停止本次分析。");
        return;
      }
      if (response.conversation) setThread(response.conversation);
      if(response.frontdesk==="greeting"){
        replaceMessages(response.messages);
        return;
      }
      cite(response.evidence);
      if (response.outbox) refer(undefined);
      setChatMessages(response.messages);
      if (response.frontdesk==="selected_mail" && !response.outbox) {
        focusComposer();
        return;
      }
      if (response.job || response.outbox || response.view) clearFullMessage();
      if (response.job) {
        setSelectedJob(response.job);
        setJobs((current) => replaceJob(current, response.job!));
        setWorkspaceView("screening");
      }
      const latestOutboxMessage = response.messages[response.messages.length - 1];
      if(response.frontdesk==="followup"&&!response.outbox) { focusComposer(); } else if (response.view==="assistant") {
        setAssistantTab(["learn_style","memory","memory_result"].includes(response.frontdesk??"")?1:response.frontdesk==="reminders"?2:response.frontdesk==="references"?3:0);
        setWorkspaceView("assistant");
      } else if (response.view==="organize" && response.organize_id) {
        setWorkspaceView("organize");
        setOrganizationId(response.organize_id);
      } else if (response.view === "projects" && client.projects) {
        const priorityTab = workspaceView==="projects" && requestedTab==="tasks" ? "tasks" : "summary";
        requestTab(response.frontdesk==="project_priority" ? priorityTab :
          response.project_tab ?? (response.project_code ? "dedicated" : undefined));
        setProjectCode(response.project_code ?? "");
        setPeriod(response.period ?? "week");
        setWorkspaceView("projects");
        refreshProjects(n => n+1);
      } else if (response.outbox) {
        syncOutboxRecord(response.outbox);
        setWorkspaceView("outbox");
        void refreshOutboxList();
      } else if (response.view === "outbox" || (!response.view && !response.job && latestOutboxMessage?.outbox_id)) {
        setWorkspaceView("outbox");
        const targetId = latestOutboxMessage?.outbox_id;
        if (targetId) void selectOutbox(targetId);
        else { setSelectedOutbox(null); void refreshOutboxList(); }
      } else if (response.view === "screening") {
        setWorkspaceView("screening");
      }
    } catch (error) {
      restoreDraft();
      showActionError(error, setActionNotice, setSessionState, "这条消息未能处理。请稍后重试。");
    } finally {
      setBusy(false);
      setPendingMessage("");
      redirectRun.current=undefined;
      setReview(undefined);
    }
  };

  const cancelScreening = async () => {
    if (!selectedJob) return;
    setBusy(true);
    setActionNotice("");
    try {
      const job = await client.cancelJob(selectedJob.id);
      setSelectedJob(job);
      setJobs((current) => replaceJob(current, job));
      setActionNotice("已请求停止当前筛选。");
    } catch (error) {
      showActionError(error, setActionNotice, setSessionState, "未能停止当前筛选，请刷新任务状态后重试。");
    } finally {
      setBusy(false);
    }
  };

  const retryScreening = async () => {
    if (!selectedJob) return;
    setBusy(true);
    setActionNotice("");
    try {
      const job = await client.retryJob(selectedJob.id);
      setSelectedJob(job);
      setJobs((current) => replaceJob(current, job));
    } catch (error) {
      showActionError(error, setActionNotice, setSessionState, "未能重新执行筛选。请检查邮箱和 AI 服务状态后再试。");
    } finally {
      setBusy(false);
    }
  };

  const retryAfterLogin = () => {
    setSessionState("loading");
    setPageError("");
    void refreshDashboard();
  };

  const assistantApi=status?.assistant_available===false?undefined:client.assistant;
  const personal=usePersonal(assistantApi,sessionState==="ready"&&status?.account?.connected?status.account.email_address??"":"",personalRefresh);
  const reminderCount=personal.data&&!personal.data.muted?personal.data.reminders.filter(r=>!r.dismissed).length:0;
  const assistantMode=workspaceView==="assistant"&&!!assistantApi;
  if (sessionState === "loading") {
    return <ScreeningLoading className={className} />;
  }

  if (sessionState === "unauthenticated") {
    return <ScreeningAccessState className={className} onRetry={retryAfterLogin} />;
  }

  if (sessionState === "failed" && !status) {
    return <ScreeningServiceFailure className={className} message={pageError} onRetry={retryAfterLogin} />;
  }

  const currentStatus = selectedJob?.status;
  const canCancel = currentStatus !== undefined && ACTIVE_STATUSES.has(currentStatus) && selectedJob?.progress.stage !== "正在取消" && !busy;
  const canRetry = selectedJob !== null && ["failed", "cancelled", "interrupted", "partial"].includes(selectedJob.status) && !busy;
  const hasCoverageWarning = (selectedJob?.coverage ?? []).some((item) => !item.complete || item.gaps.length > 0 || item.visible_count < item.reported_total);
  const hasActiveJob = Boolean(status?.active_job_id) || Boolean(selectedJob && ACTIVE_STATUSES.has(selectedJob.status));
  const account = status?.account;
  const gateway = status?.gateway;
  const mailboxMode = workspaceView === "mailbox" && !!client.workspace;
  const organizing = workspaceView === "organize" && !!client.organize;
  const projectMode = workspaceView === "projects" && !!client.projects;
  const projects = client.projects ? (
    <ProjectPanel api={client.projects} code={projectCode} period={period} onCode={setProjectCode} onPeriod={setPeriod}
      focusReport={focusReport} onTab={requestTab} requestedTab={requestedTab} onSource={(code, id) => openFullMessage("project:" + code, id)}
      onUnauthorized={handleOutboxUnauthorized} onGateway={() => setSettingsOpen(true)}
      model={gateway?.status === "unconfigured" ? "" : gateway?.model ?? ""} refreshKey={projectRefresh}/>
  ) : null;
  const canUseAI = gatewayConfigured(gateway);
  const configured = projectMode || (account?.connected === true && canUseAI);
  const canSend = (focusedMail ? canUseAI : configured) && !busy && emailView?.state!=="loading";

  return (
    <Desk.Provider value={personal.data&&!focusReport?{personal,ask,jump,observe:client.observeProject,projects:client.projects,refresh:()=>{personal.reload();refreshProjects(n=>n+1)}}:null}><main className={"resume-screening resume-screening--workspace " + (focusReport ? "is-discovery " : "") + (emailView && readingExpanded ? "is-reading-expanded " : "") + className} aria-label="MailHub 邮件工作台">
      <header className="resume-screening__topbar">
        <a className="resume-screening__brand" href={hosted ? "/workspace/" : "/workspace"} aria-label="MailHub 工作台首页" onClick={event => { if (editing) event.preventDefault(); }}>
          <span className="resume-screening__brand-mark" aria-hidden="true"><i /><i /><i /><i /></span>
          <span>MailHub</span>
        </a>
        <h1 className="resume-screening__workspace-title">邮件工作台</h1>
          {!focusReport && <WorkspaceNavigation mailbox={!!client.workspace} view={workspaceView} projects={!!client.projects} organize={!!client.organize} busy={busy} go={switchView}/>}
        <div className="resume-screening__topbar-right">
          {!focusReport&&client.search&&account?.connected&&<WorkspaceSearch key={account.email_address} search={client.search} choose={chooseHit}/>}
          {!focusReport&&<button type="button" className="fd-entry desk-fold" aria-label={folded?"展开对话":"收起对话"} title={folded?"展开对话":"收起对话"} onClick={()=>fold(!folded)}><SidebarSimpleIcon size={22} weight={folded?"regular":"duotone"}/></button>}
          {!projectMode && <span className={"resume-screening__account-pill " + (account?.connected ? "is-connected" : "is-disconnected")}>
            <span aria-hidden="true" />
            {account?.connected ? account.email_address : "邮箱未连接"}
          </span>}
          {!focusReport&&assistantApi&&account?.connected&&<button type="button" className="fd-entry" disabled={busy} aria-pressed={assistantMode} onClick={()=>{setAssistantTab(!assistantMode&&reminderCount?2:0); switchView("assistant")}} title="我的助理" aria-label={reminderCount?"我的助理 "+reminderCount+" 条提醒":"我的助理"}><BellIcon size={22}/><span className="desk-assistant-label">我的助理</span>{!!reminderCount&&<> <b aria-label={reminderCount+" 条提醒"}>{reminderCount}</b></>}</button>}
          {focusReport && <a className="resume-screening__link-button" href="/workspace/">返回工作台</a>}
          <button className="fd-entry desk-settings" type="button" disabled={editing} aria-label="设置" title="设置" onClick={() => { setActionNotice(""); setSettingsOpen(true); }}>
            <GearSixIcon size={23}/>
          </button>
          {hosted && <AccountButton disabled={editing}/>}
        </div>
      </header>

      {pageError ? <div className="resume-screening__alert" role="alert">{pageError}</div> : null}
      {editing ? <p className="resume-screening__notice" role="status">
        {outboxGuard === "dirty" ? "草稿有未保存的修改。请先保存草稿或放弃修改，再发送消息、刷新或切换页面。" : "正在更新邮件，请稍后再发送消息或切换页面。"}
      </p> : actionNotice && !settingsOpen ? <p className="resume-screening__notice" role="status">{actionNotice}</p> : null}

      <div className={"resume-screening__conversation-layout"+(folded?" desk-folded":"")} style={width?{"--desk-width":width+"%"} as React.CSSProperties:undefined}>
        {!focusReport && <section className="resume-screening__panel resume-screening__chat" aria-labelledby="resume-screening-chat-heading">
          <div role="separator" aria-label="调整对话栏宽度" aria-orientation="vertical" aria-valuemin={27} aria-valuemax={55} aria-valuenow={width??38} className="desk-resizer" tabIndex={0}
            onPointerDown={e=>e.currentTarget.setPointerCapture(e.pointerId)}
            onPointerMove={e=>{if(e.currentTarget.hasPointerCapture(e.pointerId)){const rect=e.currentTarget.parentElement!.parentElement!.getBoundingClientRect();resize(Math.max(27,Math.min(55,Math.round((e.clientX-rect.left)*100/rect.width))))}}}
            onDoubleClick={()=>resize(undefined)}
            onKeyDown={e=>{if(["ArrowLeft","ArrowRight"].includes(e.key)){e.preventDefault();resize(Math.max(27,Math.min(55,(width??38)+(e.key==="ArrowRight"?2:-2))))}}}/>
          {showHistory && thread && client.history ? <ConversationHistory active={thread.id} busy={busy}
            search={client.history} manage={manageConversation} close={closeHistory} onError={showHistoryError}/> : <>
          <div className="resume-screening__chat-heading">
            <div><h2 id="resume-screening-chat-heading">{canUseAI?"Frontdesk":client.projects ? "工作台对话" : "邮件与简历对话"}</h2></div>
            {thread&&client.manageChat&&client.history&&
            <ConversationTools thread={thread} view={workspaceView} busy={busy} manage={manageConversation} showHistory={()=>setShowHistory(true)}/>
            }
            <span className={"resume-screening__chat-readiness " + (configured ? "ready" : "warning")}>
              {assistantMode&&configured?(personal.data?.temporary?"记忆已停用":"个人助理"):organizing && configured ? "只读整理" : projectMode ? "项目查询" : hasActiveJob && workspaceView === "screening" ? "筛选进行中" : configured ? "可以开始" : "需要完成设置"}
            </span>
          </div>

          <div ref={chatLog} className="resume-screening__chat-history" role="log" aria-label={client.projects ? "工作台对话记录" : "邮件与简历对话记录"} aria-live="polite"
            onScroll={e=>{const el=e.currentTarget;setAwayFromEnd(el.scrollHeight-el.scrollTop-el.clientHeight>120);}}>
            {thread?.hidden ? <div className="thread-restore" title="之前的消息已隐藏，仍会沿用本次对话的上下文">
              {!chatMessages.length&&!chatLoading&&<p>已清屏，仍会沿用本次对话的上下文。</p>}
              <button type="button" disabled={busy} onClick={()=>void manageConversation({action:"reveal"})}>显示之前的 {thread.hidden} 条消息</button>
            </div> : null}
            {!chatMessages.length && !thread?.hidden && !chatLoading ? (
              <div className="resume-screening__chat-welcome">
                <span className="resume-screening__chat-mark" aria-hidden="true">✦</span>
                <h3>{focusedMail?(focusedMail.ids.length===1?"想了解这封邮件的哪些细节？":"这组邮件里，你想先看什么？"):assistantMode?"今天想先处理什么？":organizing?"快速整理邮件":projectMode?"想了解哪些项目？":(mailboxMode||workspaceView==="outbox")?"想处理哪封邮件？":"你想找什么样的人选？"}</h3>
                <p>{focusedMail?"可以追问正文、可读附件和待办事项。":assistantMode?"询问项目职责、近期提醒，或告诉我你的工作偏好。":organizing?"选择示例或直接输入要求。":projectMode?"查看进展、待办或项目日历。":mailboxMode?"可在右侧浏览原件，或告诉我想整理哪些邮件。":workspaceView==="outbox"?"描述收件人和内容，先生成一封可编辑的草稿。":"说出岗位和技能要求，筛选结果会在右侧分组显示。"}</p>
                {(focusedMail?[["总结邮件","概括邮件和附件的要点，列出需要跟进的事项。"],["分析风险","有哪些潜在风险、未解决的问题或即将到期的事项？"]]:assistantMode?[["我的职责","我在各项目中负责什么？哪些还需要核实？"],["近期重点","最近我该优先跟进哪些事项？"]]:organizing ? sortPrompts : projectMode ? [["项目周报","汇总本周的项目进展，生成周报"],["项目待办","查看项目待办"]] :
                  mailboxMode ? [["快速整理","帮我整理本周收件箱中需要回复的邮件，按客户分组"],["撰写邮件","帮我起草一封询问交付进度的邮件"]] :
                  workspaceView==="outbox" ? [["撰写邮件","帮我起草一封询问交付进度的邮件"],["邮件状态",selectedOutbox?"查看当前邮件的发送情况":"查看最近一封邮件的发送情况"]] :
                  [["筛选示例","筛选居住在浦东新区，月薪7000–9000元，有成本核算经验的会计简历"]]
                ).map(([label,text])=><button key={label} type="button" className="resume-screening__prompt-example"
                    disabled={busy || !!chatDraft.trim()} onClick={()=>{setChatDraft(text);focusComposer();}}>
                  <span>{label}</span><strong>{text}</strong><span aria-hidden="true">→</span>
                </button>)}
              </div>
            ) : chatMessages.map((message) => (
              <article className={"resume-screening__chat-message " + message.role} key={message.id}>
                <span className="resume-screening__chat-role">{message.role === "user" ? "你" : "MailHub"}</span>
                {message.role==="assistant"
                  ? <AssistantAnswer text={message.organize_id && message.organize_id===organizationNotice?.id ? organizationNotice.text : message.content}
                      sources={message.mail_sources} openSource={openChatSource} busy={busy}/>
                  : <p>{message.content}</p>}
                <time dateTime={message.created_at}>{formatDate(message.created_at)}</time>
                {client.workspace && thread && message===chatMessages.at(-1) && message.role==="assistant" &&
                  message.run_id && message.read_resume && (resuming || message.read_resume.expires_at*1000>Date.now()) &&
                  <button type="button" className="resume-screening__link-button" disabled={busy}
                    onClick={()=>void resumeRead(message)}>{resuming?"正在恢复原查询…":"继续查询"}</button>}
                {message.job_id ? <button type="button" className="resume-screening__link-button" disabled={busy} onClick={() => void selectJob(message.job_id!)}>查看这轮结果</button> : null}
                {message.organize_id && client.organize && <button type="button" className="resume-screening__link-button"
                  disabled={busy} onClick={()=>{clearFullMessage();setWorkspaceView("organize");setOrganizationId(message.organize_id!);}}>查看这轮整理</button>}
                {!!message.mail_sources?.length && <details className="message-sources"><summary><PaperclipIcon size={18}/>查看 {message.mail_sources.length} 封原件<CaretDownIcon size={15}/></summary>
                {message.mail_sources.map((source,index)=><button type="button" className="resume-screening__link-button mail-source-link" key={source.id}
                  disabled={busy} onClick={()=>openChatSource(source)}>查看原件 {source.number??index+1} · {cleanAnswer(source.subject)} <ArrowUpRightIcon size={16}/></button>)}
                </details>}
                {message.outbox_id ? <button type="button" className="resume-screening__link-button" disabled={busy} onClick={() => void selectOutbox(message.outbox_id!)}>查看邮件</button> : null}
                {!!message.steps?.length && <div className="mail-plan">
                  <strong>{message.resolution||"待确认的操作"}</strong>
                  {message.steps.map((step,i)=><details key={i}>
                    <summary>{step.outcome && <b>{step.outcome} · </b>}{({task:"待办",progress:"进展",event:step.remind?"到时提醒（北京时间）":"仅日程（北京时间）"})[step.kind]} · {step.expected_day && <>从 {step.expected_day} {step.expected_clock} 改至 </>}{[step.project,step.day,step.clock,step.text].filter(Boolean).join(" ")}
                      {step.kind==="event" && step.remind && ` · 按当前邮箱的机器人设置发送数量，未启用时仅在${hosted ? "工作台" : "本机"}记录`}
                    </summary>
                    <small>原件 {step.number} · {step.quote}</small>
                    {!step.outcome && !message.resolution && <div>
                      <button type="button" disabled={busy} onClick={()=>void resolvePlan(message.id,"apply",i)}>应用第 {i+1} 项</button>
                      <button type="button" disabled={busy} onClick={()=>void resolvePlan(message.id,"dismiss",i)}>忽略第 {i+1} 项</button>
                    </div>}
                  </details>)}
                  {!message.resolution && <div>
                    <button type="button" disabled={busy} onClick={()=>void resolvePlan(message.id,"apply")}>应用 {message.steps.filter(step=>!step.outcome).length} 项</button>
                    <button type="button" disabled={busy} onClick={()=>void resolvePlan(message.id,"dismiss")}>忽略</button>
                  </div>}
                </div>}
              </article>
            ))}
            {chatLoading&&<article className="resume-screening__chat-message user"><p>{pendingMessage}</p></article>}
            {chatLoading ? <div className="resume-screening__chat-pending" role="status"><span className="resume-screening__spinner" aria-hidden="true" />{review?.status||(focusedMail?"正在核对邮件和附件…":"正在处理请求…")}
              {!!review?.generated&&<span>答复已生成 {review.generated} 字</span>}
              {review?.draftId&&<button type="button" className="resume-screening__link-button" disabled={!review.preview}
                aria-expanded={typeof review.preview==="object"&&!review.collapsed}
                onClick={()=>setReview(current=>current?.preview==="error"?{...current,preview:undefined}:
                  current&&{...current,collapsed:!current.collapsed})}>
                {!review.preview?"正在读取草稿…":review.preview==="error"?"重新读取":review.collapsed?"查看草稿":"收起草稿"}
              </button>}
              {reviewId&&!review?.draftId&&!review?.committing&&<button type="button" className="resume-screening__link-button" disabled={review?.stopping} onClick={()=>void stopReview()}>停止分析</button>}
              {!!review?.activity?.length&&<ul className="resume-screening__activity">{review.activity.map((line,i)=><li key={i}>{line}</li>)}</ul>}
            </div> : null}
            {review?.temporary&&<section aria-label="临时草稿" className="resume-screening__temporary" aria-live="off">
              <strong>草稿生成中 · 未核验，未保存</strong>
              <div>{review.temporary}</div>
            </section>}
            {review?.preview==="error"&&<p role="alert">暂时无法预览草稿，请重试。</p>}
            {typeof review?.preview==="object"&&!review.collapsed&&<SavedDraftPreview record={review.preview}/>}
          </div>

          {awayFromEnd && <button type="button" className="thread-jump" onClick={jumpToLatest}>↓ 回到最新消息</button>}
          {!projectMode && (!account?.connected || !canUseAI) ? (
            <div className="resume-screening__chat-setup-hint">
              <span>{!account?.connected ? "先用邮箱授权码连接邮箱，设置里有获取步骤。" : gateway?.status==="unavailable" ? "AI 服务暂不可用，请在设置中检查连接。" : "使用对话和简历筛选前，请先配置 AI 服务。"}</span>
              <button type="button" className="resume-screening__link-button" onClick={() => { setActionNotice(""); setSettingsOpen(true); }}>打开设置</button>
            </div>
          ) : hasActiveJob && workspaceView === "screening" ? (
            <p className="resume-screening__chat-setup-hint" role="status">当前筛选正在运行。你仍可在对话中处理邮件；筛选进度可在右侧查看。</p>
          ) : null}

          <form className="resume-screening__composer" onSubmit={(event) => void sendScreeningRequest(event)}>
            {focusedMail && <div className="mail-focus">
              <div className="work-chip"><span title={mailLabel}>{mailLabel}</span>
                <button type="button" disabled={busy} aria-label="取消邮件引用" onClick={()=>{if(emailView){detach(true);refer(undefined)}else selectMailIds([])}}><XIcon size={16}/></button>
              </div>
              <div className="mail-quick">
                <button type="button" disabled={busy||!canUseAI} onClick={()=>quickMail("summary")}>总结邮件</button>
                {!emailView&&canDraftOriginal&&<>
                  <button type="button" disabled={busy} onClick={()=>quickMail("reply")}>回复</button>
                  <button type="button" disabled={busy} onClick={()=>quickMail("forward")}>转发</button>
                </>}
              </div>
            </div>}
            {detached && emailView?.state==="ready" && <button type="button" className="resume-screening__link-button" onClick={()=>detach(false)}>引用当前邮件</button>}
            {!focusedMail&&reference&&(projectMode||assistantMode)&&<div className="work-chip"><span title={reference.label}>引用 · {reference.label}</span><button type="button" aria-label="移除引用" onClick={()=>refer(undefined)}><XIcon size={16}/></button></div>}
            {!focusedMail&&evidence&&<button className="resume-screening__link-button" type="button" disabled={busy} onClick={()=>openFullMessage("project:discovery",evidence)}>查看核对依据 ↗</button>}
            {!!draft.unsent.length&&<button type="button" className="resume-screening__link-button" disabled={busy}
              onClick={()=>{
                const [text,...rest]=draft.unsent;
                updateDraft({text,unsent:chatDraft?[...rest,chatDraft]:rest});
                focusComposer();
              }}>{chatDraft?"切换草稿（保留当前输入）":"恢复上一条草稿"}</button>}
            <label htmlFor="resume-screening-chat-input">消息<small aria-hidden="true">{chatLoading?"可先输入补充要求":"Ctrl + Enter 发送"}</small></label>
            <textarea
              ref={composer}
              onKeyDown={e=>{
                if (e.key==="Enter" && (e.ctrlKey || e.metaKey) && !e.nativeEvent.isComposing && !e.repeat) {
                  e.preventDefault();
                  if (canSend && chatDraft.trim()) e.currentTarget.form?.requestSubmit();
                }
              }}
              id="resume-screening-chat-input"
              value={chatDraft}
              onChange={(event) => setChatDraft(event.target.value)}
              placeholder={reference&&projectMode?"继续追问…":focusedMail?"询问邮件内容、附件或下一步行动…":assistantMode?"告诉我你的职责，或询问最近需要跟进的事…":organizing ? "例如，找出本周需要我回复的邮件，按客户分组…" : projectMode ? "询问项目进展、风险或到期事项…" : workspaceView==="screening" ? "描述岗位、技能和工作地点…" : "描述你想撰写、转发或查找的邮件…"}
              rows={2}
              maxLength={2000}
              readOnly={workspaceBusy&&!chatLoading}
            />
            {chatDraft.length>2000&&<span role="alert">合并后超出 {chatDraft.length-2000} 字，请精简后发送。</span>}
            <div className="resume-screening__composer-footer">
              <span>{focusedMail?"仅引用当前邮件范围":assistantMode?(personal.data?.temporary?"个人记忆已停用":personal.data?.paused?"已暂停学习":"直接说出变化，随时纠正我的理解"):organizing ? "只读整理，不发送或移动邮件" : projectMode ? `自动跟踪仅更新${hosted ? "工作台" : "本机"}记录` : "草稿仅在你明确发送后寄出"}</span>
              {reviewId&&!review?.draftId&&!review?.committing&&chatDraft.trim()?<button type="button" className="resume-screening__link-button"
                disabled={review?.stopping} onClick={()=>void stopReview(true)}>停止并修改方向</button>:
              <button className="resume-screening__button resume-screening__button--primary" type="submit" disabled={!canSend || !chatDraft.trim()||chatDraft.length>2000} aria-label={chatLoading?"正在处理…":"发送消息"} title="发送消息 · Ctrl + Enter">
                <PaperPlaneTiltIcon size={22} weight="bold"/>
              </button>}
            </div>
          </form>
          </>}
        </section>}

        <section ref={results} className="resume-screening__results-column" aria-label="邮件与简历工作区">
          {!focusReport && client.workspace && (mailboxMode || workspaceView === "outbox") && !emailView &&
            <nav className="mb-tabs" aria-label="邮件视图">
              <button type="button" aria-pressed={mailboxMode} disabled={busy} onClick={()=>switchView("mailbox")}>全部邮件</button>
              <button type="button" aria-pressed={!mailboxMode} disabled={busy} onClick={()=>switchView("outbox")}>草稿与发送记录</button>
            </nav>}
          {mailboxMode && client.workspace && <div hidden={!!emailView} style={{minWidth:0}}>
            {account?.connected ? <MailboxPanel key={account.email_address+":"+mailboxVersion} request={client.workspace}
              selected={mailIds} onSelection={ids=>{selectMailIds(ids);if(ids.length){fold(false);setShowHistory(false)}}}
              onUnauthorized={handleOutboxUnauthorized} open={id=>openFullMessage("mailbox",id)}/> :
              <div className="resume-screening__mail-start">
                <h3>在这里查看收件箱</h3>
                <p>准备好邮箱地址和客户端授权码。连接后就能浏览邮件，无需先配置 AI 服务。</p>
                <button type="button" className="resume-screening__button resume-screening__button--primary" onClick={()=>setSettingsOpen(true)}>连接邮箱后浏览邮件</button>
              </div>}
          </div>}
          {assistantMode&&<div hidden={!!emailView}><AssistantPanel key={String(personal.data?.scope)+assistantTab} initialTab={assistantTab} model={personal} open={id=>openFullMessage("project:discovery",id)}/></div>}
          {projects && <div key={thread?.id} hidden={!projectMode||!!emailView}>{projects}</div>}
          {organizing && client.organize && <div hidden={!!emailView}>
            <OrganizePanel key={organizationId} id={organizationId} load={client.organize} hasDraft={!!chatDraft.trim()||busy}
              onError={showHistoryError} onProgress={setOrganizationNotice} reuse={text=>{setChatDraft(text);closeHistory();}}
              open={id=>openFullMessage("organize:"+organizationId,id)}/>
          </div>}
          {emailView ? (
            <EmailDetailView fromAssistant={assistantMode} busy={busy} onAction={canDraftOriginal?quickMail:undefined}
              className={className}
              view={emailView}
              expanded={readingExpanded}
              onToggleExpanded={() => setReadingExpanded(!readingExpanded)}
              onBack={closeFullMessage}
              onRetry={() => void loadFullMessage(emailView.jobId, emailView.resultId)}
            />
          ) : projectMode || organizing || assistantMode || mailboxMode ? null : workspaceView === "outbox" ? (
            <OutboxPanel
              workspaceBusy={workspaceBusy}
              onGuardChange={setOutboxGuard}
              records={outboxRecords}
              record={selectedOutbox}
              loading={outboxLoading}
              error={outboxError}
              client={client}
              onSelect={(id) => void selectOutbox(id)}
              onRecordChange={syncOutboxRecord}
              onRefreshList={refreshOutboxList}
              onOpenMessage={openFullMessage}
              onUnauthorized={handleOutboxUnauthorized}
            />
          ) : selectedJob ? (
            <JobPanel
              job={selectedJob}
              jobs={jobs}
              availableFolders={status?.folders ?? []}
              orderedResults={orderedResults}
              page={resultPage}
              onPageChange={setResultPage}
              query={query}
              groupFilter={groupFilter}
              busy={busy}
              canCancel={canCancel}
              canRetry={canRetry}
              coverageWarning={hasCoverageWarning}
              onSelect={selectJob}
              onQueryChange={setQuery}
              onGroupChange={setGroupFilter}
              onCancel={() => void cancelScreening()}
              onRetry={() => void retryScreening()}
              onOpenMessage={openFullMessage}
            />
          ) : (
            <section className="resume-screening__panel resume-screening__results-empty" aria-labelledby="resume-screening-results-empty-heading">
              <div className="resume-screening__first-run-art" aria-hidden="true"><span>✦</span><i /><i /><i /></div>
              <p className="resume-screening__eyebrow">筛选结果</p>
              <h2 id="resume-screening-results-empty-heading">{jobs.length ? "开始新的简历筛选" : "结果会显示在这里"}</h2>
              <p>{jobs.length ? "可以在对话中提出新要求，也可以继续查看已有的筛选结果。" : "发送筛选请求后，这里会显示进度、邮件覆盖情况和结果汇总。"}</p>
              {jobs.length ? <button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={() => void selectJob(jobs[0].id)} disabled={busy}>查看最近一次筛选</button> : null}
            </section>
          )}
        </section>
      </div>

      {settingsOpen ? (
        <SettingsDialog
          workspace={client.workspace}
          onUnauthorized={handleOutboxUnauthorized}
          onUpdated={async () => {
            const next = await client.getStatus();
            setStatus(next);
          }}
          account={account ?? { connected: false, email_address: null }}
          gateway={gateway ?? { status: "unknown" }}
          busy={busy}
          hasActiveJob={hasActiveJob}
          canCheckMailbox={!!client.checkMailbox}
          gatewayBaseUrl={gatewayBaseUrl}
          gatewayModel={gatewayModel}
          gatewayApiKey={gatewayApiKey}
          notice={actionNotice}
          onClose={() => setSettingsOpen(false)}
          onGatewayBaseUrlChange={setGatewayBaseUrl}
          onGatewayModelChange={setGatewayModel}
          onGatewayApiKeyChange={setGatewayApiKey}
          onMailboxSubmit={submitMailbox}
          onGatewaySubmit={(event) => void submitGateway(event)}
          onCheckGateway={() => void checkSavedGateway()}
        />
      ) : null}
    </main></Desk.Provider>
  );
}
function mailboxNotice(status: ResumeScreeningStatus | null) {
  return status?.account.connected ? "邮箱连接已更新。" : "邮箱连接请求已提交，但暂时无法确认连接状态。请刷新工作台后核对。";
}

function smtpProblem(code?:string) {
  if (code === "smtp_host_unconfigured") return "未配置 SMTP 服务器，请填写自定义服务器。";
  if (code === "smtp_tls_unavailable") return "服务器未提供 STARTTLS，请核对 SMTP 端口。";
  if (code === "smtp_authentication_failed") return "SMTP 登录失败，请检查授权码和发信权限。";
  return "SMTP 连接失败，请核对服务器、端口和网络。";
}

function MailboxSettings({account, disabled, canCheck, submit}: {
  account:ResumeScreeningAccount; disabled:boolean; canCheck:boolean;
  submit:(input:MailboxInput, checkOnly:boolean)=>Promise<MailboxCheck | undefined>;
}) {
  const [address, setAddress] = useState(account.email_address ?? "");
  const [custom, setCustom] = useState(!!account.custom_servers);
  const [code, setCode] = useState("");
  const [result, setResult] = useState<MailboxCheck>();
  const [pending, setPending] = useState<"save"|"check">();
  const sameAddress = address.trim().toLowerCase() === account.email_address?.toLowerCase();
  const reset = () => { setCode(""); setResult(undefined); };
  const connect = async (event:FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (disabled || pending || !code.trim()) return;
    const form = new FormData(event.currentTarget);
    const check = (event.nativeEvent as SubmitEvent).submitter?.getAttribute("value")==="check";
    const input:MailboxInput = {email_address:address.trim(), authorization_code:code.trim(),
      ...(custom ? {
        imap_host:String(form.get("imap_host")).trim(), imap_port:Number(form.get("imap_port")),
        smtp_host:String(form.get("smtp_host")).trim(), smtp_port:Number(form.get("smtp_port")),
      } : {})};
    setPending(check?"check":"save");
    reset();
    try { setResult(await submit(input, check)); }
    finally { setPending(undefined); }
  };
  return <form onSubmit={connect} className="resume-screening__form-stack">
    <label>邮箱地址
      <input type="email" autoComplete="email" maxLength={254} required disabled={disabled} value={address}
        onChange={event=>{reset();setAddress(event.target.value);}} placeholder="name@example.com"/>
    </label>
    <button type="button" className="resume-screening__link-button" disabled={disabled} aria-expanded={custom}
      onClick={()=>{reset();setCustom(value=>!value);}}>{custom?"改用自动识别":"自定义邮件服务器"}</button>
    {custom ? <div key={String(sameAddress)} className="resume-screening__form-stack" onChange={reset}>
      {(["imap","smtp"] as const).map(protocol=><div key={protocol} style={{display:"grid", gridTemplateColumns:"minmax(0,1fr) 100px",gap:12}}>
        <label>{protocol.toUpperCase()} 服务器
          <input name={protocol+"_host"} required disabled={disabled} autoComplete="off" maxLength={253} pattern="[A-Za-z0-9.\-]+"
            defaultValue={sameAddress ? account[`${protocol}_host`] : ""} placeholder={protocol+".example.com"}/>
        </label>
        <label>{protocol.toUpperCase()} 端口
          <input name={protocol+"_port"} type="number" required disabled={disabled} min={1} max={65535}
            defaultValue={(sameAddress ? account[`${protocol}_port`] : undefined) ?? (protocol==="imap"?993:465)}/>
        </label>
      </div>)}
      <p className="resume-screening__field-help">请核对两个服务器均属于你的邮箱服务商。使用 SSL/TLS 连接，SMTP 端口 587 使用 STARTTLS。修改地址或端口后需重新输入授权码。</p>
    </div> : <p className="resume-screening__field-help">常用邮箱会自动识别。企业邮箱如需手动设置，请向管理员确认服务器和端口。</p>}
    <label>IMAP 客户端授权码
      <input type="password" autoComplete="new-password" maxLength={512} required disabled={disabled} value={code}
        onChange={event=>setCode(event.target.value)} aria-describedby="resume-screening-auth-help"/>
    </label>
    <p id="resume-screening-auth-help" className="resume-screening__field-help">请勿填写邮箱登录密码，也不要把密码或授权码发到对话里。提交后会清空输入框。{canCheck && "可直接保存，或先验证收发权限。仅验证不会保存或发信。"}</p>
    {result && <div role="status" className="resume-screening__field-help">
      <p>{result.imap.ok ? `IMAP 可读取收件箱，当前可见 ${result.imap.visible} 封，服务器报告 ${result.imap.reported} 封。` : "IMAP 验证失败，请检查服务器、端口、授权码和收件权限。"}</p>
      {result.imap.ok && result.imap.visible < result.imap.reported && <p>收件箱历史范围不完整，请在网页版邮箱检查 IMAP 客户端收取范围。</p>}
      <p>{result.smtp.ok ? "SMTP 登录成功。" : smtpProblem(result.smtp.code)}本次未发送邮件，也未保存连接。</p>
      {result.imap.ok && result.smtp.ok && <p>确认收取范围后，重新输入授权码，再点“保存邮箱连接”。</p>}
    </div>}
    <div className="resume-screening__mail-actions">
      {canCheck && <button className="resume-screening__button resume-screening__button--secondary" type="submit" value="check"
        disabled={disabled || !address.trim() || !code.trim()}>{pending==="check"?"正在验证…":"仅验证连接"}</button>}
      <button className="resume-screening__button resume-screening__button--primary" type="submit" value="save"
        disabled={disabled || !address.trim() || !code.trim()}>{pending==="save"?"正在连接…":"保存邮箱连接"}</button>
    </div>
  </form>;
}

function SettingsDialog(props: {
  workspace?: WorkspaceRequest;
  onUpdated: () => Promise<void>;
  onUnauthorized: () => void;
  account: ResumeScreeningAccount;
  gateway: ResumeScreeningGateway;
  busy: boolean;
  hasActiveJob: boolean;
  canCheckMailbox: boolean;
  gatewayBaseUrl: string;
  gatewayModel: string;
  gatewayApiKey: string;
  notice: string;
  onClose: () => void;
  onGatewayBaseUrlChange: (value: string) => void;
  onGatewayModelChange: (value: string) => void;
  onGatewayApiKeyChange: (value: string) => void;
  onMailboxSubmit: (input:MailboxInput, checkOnly:boolean) => Promise<MailboxCheck | undefined>;
  onGatewaySubmit: (event: FormEvent<HTMLFormElement>) => void;
  onCheckGateway: () => void;
}) {
  return (
    <div className="resume-screening__modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) props.onClose(); }}>
      <section className="resume-screening__settings-dialog" role="dialog" aria-modal="true" aria-labelledby="resume-screening-settings-heading" tabIndex={-1}>
        <div className="resume-screening__settings-heading">
          <div><h2 id="resume-screening-settings-heading">工作台设置</h2></div>
          <button type="button" className="resume-screening__icon-button" onClick={props.onClose} aria-label="关闭设置">×</button>
        </div>
        {props.notice ? <p className="resume-screening__notice" role="status">{props.notice}</p> : null}

        <section className="resume-screening__settings-section" aria-labelledby="resume-screening-mail-settings-heading">
          <div className="resume-screening__settings-section-head"><div><h3 id="resume-screening-mail-settings-heading">邮箱连接</h3><p>连接后即可收件，发信需你确认</p></div><StatusDot state={props.account.connected ? "ready" : "missing"} label={props.account.connected ? "已连接" : "未连接"} /></div>
          {props.account.connected && <p className="resume-screening__connected-summary">{props.account.email_address}</p>}
          <details className="resume-screening__disclosure resume-screening__mail-guide">
            <summary>如何获取授权码和设置收取范围？</summary>
            <ol>
              <li><strong>开启收发服务</strong>登录网页版邮箱，在“设置”里开启 IMAP（收件）和 SMTP（发件）。</li>
              <li><strong>选择邮件范围</strong>需要历史邮件时，将“客户端收取范围”设为“全部邮件”（如有此选项）。</li>
              <li><strong>获取授权码</strong>在“客户端设置”或“账户安全”中生成“客户端授权码”或“应用专用密码”。</li>
              <li><strong>返回工作台</strong>{props.account.connected && "展开“更换邮箱连接”。"}填入完整邮箱地址和授权码，点“保存邮箱连接”。</li>
            </ol>
          </details>
          {props.account.connected && <div className="resume-screening__mail-next">
            {props.workspace && <p>打开“邮件”中的“全部邮件”，点选一封邮件查看原文。</p>}
            {props.gateway.status === "unconfigured" && <p>使用对话前，请先在下方配置 AI 服务。</p>}
            {props.workspace ? <p>勾选邮件后，可在对话里点“总结邮件”，也可以问“哪些事项需要我回复？请列出截止日期”。</p> : <p>从“更多”打开“简历筛选”，输入岗位和技能要求，发送后查看分组结果。</p>}
          </div>}
          <details className="resume-screening__disclosure" open={!props.account.connected}>
            <summary>{props.account.connected ? "更换邮箱连接" : "连接邮箱"}</summary>
            <MailboxSettings account={props.account} disabled={props.busy || props.hasActiveJob}
              canCheck={props.canCheckMailbox} submit={props.onMailboxSubmit}/>
          </details>
        </section>
        <section className="resume-screening__settings-section" aria-labelledby="resume-screening-ai-settings-heading">
          {props.workspace ? <GatewayProfiles request={props.workspace} gateway={props.gateway}
            onUpdated={props.onUpdated} onUnauthorized={props.onUnauthorized}/> : <>
          <div className="resume-screening__settings-section-head"><div><h3 id="resume-screening-ai-settings-heading">AI 服务</h3><p>用于项目分析、对话和简历筛选</p></div><StatusDot state={props.gateway.status === "ready" ? "ready" : props.gateway.status === "unavailable" ? "warning" : "missing"} label={gatewayLabel(props.gateway.status)} /></div>
          {gatewayConfigured(props.gateway) ? <p className="resume-screening__connected-summary">{props.gateway.model || "模型已配置"}{props.gateway.base_url ? " · " + props.gateway.base_url : ""} · 密钥保存在{isHosted() ? "工作台" : "本机服务"}中</p> : <p className="resume-screening__setup-hint">连接 AI 服务后即可处理邮件和简历请求。</p>}
          <details className="resume-screening__disclosure" open={!gatewayConfigured(props.gateway)}>
            <summary>{gatewayConfigured(props.gateway) ? "修改 AI 服务配置" : "配置 AI 服务"}</summary>
            <form onSubmit={props.onGatewaySubmit} className="resume-screening__form-stack">
              <label>服务地址
                <input type="url" required maxLength={1000} disabled={props.busy || props.hasActiveJob} value={props.gatewayBaseUrl} onChange={(event) => props.onGatewayBaseUrlChange(event.target.value)} placeholder="https://api.example.com/v1" />
              </label>
              <label>模型名称
                <input type="text" required maxLength={200} disabled={props.busy || props.hasActiveJob} value={props.gatewayModel} onChange={(event) => props.onGatewayModelChange(event.target.value)} placeholder="模型名称" />
              </label>
              <label>API 密钥
                <input type="password" autoComplete="new-password" maxLength={2000} required disabled={props.busy || props.hasActiveJob} value={props.gatewayApiKey} onChange={(event) => props.onGatewayApiKeyChange(event.target.value)} placeholder="输入新密钥" />
              </label>
              <p className="resume-screening__field-help">密钥仅在提交时发送；保存后会从页面清除。</p>
              <button className="resume-screening__button resume-screening__button--secondary" type="submit" disabled={props.busy || props.hasActiveJob || !props.gatewayBaseUrl.trim() || !props.gatewayModel.trim() || !props.gatewayApiKey}>{props.busy ? "正在检查…" : "保存并检查连接"}</button>
              {props.gateway.base_url && props.gateway.model && props.gateway.status !== "unconfigured" ? <button className="resume-screening__link-button" type="button" disabled={props.busy || props.hasActiveJob} onClick={props.onCheckGateway}>检查当前已保存的配置</button> : null}
              {props.hasActiveJob ? <p className="resume-screening__field-help">筛选任务运行时，连接配置暂不可修改。</p> : null}
            </form>
          </details>
          </>}
        </section>
        <WorkBuddySettings />
        <WorkspaceAppearanceSettings />
        <p className="resume-screening__settings-privacy">简历筛选只读取邮件；邮件草稿仅在你明确发送后寄出。</p>
      </section>
    </div>
  );
}

function EmailDetailView({ className, view, expanded, onToggleExpanded, onBack, onRetry,fromAssistant, busy, onAction }: {
  busy:boolean;
  onAction?: (action:MailAction)=>void;
  fromAssistant:boolean;
  className: string;
  view: { jobId: string; resultId: string; state: "loading" | "ready" | "failed"; message?: ResumeScreeningFullMessage };
  expanded: boolean;
  onToggleExpanded: () => void;
  onBack: () => void;
  onRetry: () => void;
}) {
  const rawHref = fullMessageRawHref(view.jobId, view.resultId);
  const fromReport = view.jobId === "project:discovery";
  const tab = fromReport ? new URLSearchParams(window.location.search).get("tab") : "";
  const backLabel = view.jobId==="mailbox" ? "返回邮件列表" : fromAssistant?"返回我的助理":view.jobId.startsWith("organize:") ? "返回整理结果" : !fromReport ? "返回工作台" : tab === "calendar" ? "返回日历" : tab === "tasks" ? "返回待办" : "返回项目汇总";
  if (view.state === "loading") {
    return <section className={"resume-screening--email-embedded is-loading " + className} aria-busy="true"><section className="resume-screening__state-card"><span className="resume-screening__spinner" aria-hidden="true" /><h2>正在读取完整邮件</h2><p>正在加载邮件正文和附件提取内容。</p><button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={onBack}>{backLabel}</button></section></section>;
  }
  if (view.state === "failed" || !view.message) {
    return <section className={"resume-screening--email-embedded is-failed " + className}><section className="resume-screening__state-card"><h2>无法读取完整邮件</h2><p>邮件正文暂时无法加载。你可以重试，或下载原始邮件继续查看。</p><div className="resume-screening__email-actions"><button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={onBack}>{backLabel}</button><button type="button" className="resume-screening__button resume-screening__button--primary" onClick={onRetry}>重试读取</button><MessageDownload className="resume-screening__button resume-screening__button--secondary" href={rawHref} download="mailhub-message.eml">下载原始邮件</MessageDownload></div></section></section>;
  }
  const message = view.message;
  const recipients = Array.isArray(message.to) ? message.to.join("、") : message.to;
  return (
    <section className={"resume-screening--email-embedded " + className} aria-label="完整邮件视图">
      <header className="resume-screening__email-toolbar">
        <button type="button" className="resume-screening__back-button" onClick={onBack}>{backLabel}</button>
        {onAction && <div className="mail-quick">
          <button type="button" disabled={busy} onClick={()=>onAction("reply")}>回复</button>
          <button type="button" disabled={busy} onClick={()=>onAction("forward")}>转发</button>
        </div>}
        {!fromReport && <button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={onToggleExpanded} aria-pressed={expanded}>{expanded ? "恢复双栏" : "展开阅读"}</button>}
      </header>
      <article className="resume-screening__email-card">
        <div className="resume-screening__email-head"><div><p className="resume-screening__eyebrow">原始邮件 · 只读</p><h2>{message.subject || "（无主题）"}</h2></div><MessageDownload className="resume-screening__button resume-screening__button--secondary" href={rawHref} download="mailhub-message.eml">下载原始邮件 (.eml)</MessageDownload></div>
        <dl className="resume-screening__email-meta">
          <div><dt>发件人</dt><dd>{message.sender || "未提供"}</dd></div>
          <div><dt>收件人</dt><dd>{recipients || "未提供"}</dd></div>
          <div><dt>时间</dt><dd>{formatDate(message.date)}</dd></div>
        </dl>
        {message.truncated ? <p className="resume-screening__email-warning" role="status">邮件内容未能完整展示，请下载原始邮件查看。</p> : null}
        {message.issues.length ? <div className="resume-screening__email-warning" role="status"><strong>邮件内容提示</strong><ul>{message.issues.map((issue, index) => <li key={index}>{mailIssueLabel(issue)}</li>)}</ul></div> : null}
        <EmailBody key={view.jobId + ":" + view.resultId} html={message.body_html} text={message.body_text} inlineImages={message.inline_images} />
        <section className="resume-screening__email-attachments" aria-labelledby="resume-screening-attachments-heading"><h2 id="resume-screening-attachments-heading">附件内容 <span>{message.attachments.filter(a=>!a.inline).length}</span>{message.attachments.some(a=>a.inline) && <> · 内嵌图 <span>{message.attachments.filter(a=>a.inline).length}</span></>}</h2>
          {message.attachments.length ? message.attachments.map((attachment, index) => (
            <article className="resume-screening__attachment" key={index}>
              <div className="resume-screening__attachment-heading"><div><h3>{attachment.name || "未命名附件"}</h3><p>{attachment.inline && "正文内嵌图 · "}{attachmentTypeLabel(attachment.mime)}{attachment.engine==="parsecore" && " · 深度解析"}{attachment.pages ? " · "+attachment.pages+" 页" : ""}{attachment.tables ? " · "+attachment.tables+" 个表格" : ""}</p></div><span>{attachmentStatusLabel(attachment.status)}</span></div>
              {attachment.text ? <pre>{attachment.text}</pre> : <p className="resume-screening__attachment-empty">没有可显示的附件提取文本。下载原始邮件以查看附件。</p>}
            </article>
          )) : <p className="resume-screening__attachment-empty">这封邮件没有附件。</p>}
        </section>
        <div className="resume-screening__email-bottom"><button type="button" className="resume-screening__back-button" onClick={onBack}>← {backLabel}</button><MessageDownload className="resume-screening__button resume-screening__button--secondary" href={rawHref} download="mailhub-message.eml">下载原始邮件 (.eml)</MessageDownload></div>
      </article>
    </section>
  );
}

function messagePath(jobId:string,resultId:string) {
  const base=jobId==="mailbox" ? "mailbox" : jobId.startsWith("organize:") ? "organize/"+encodeURIComponent(jobId.slice(9)) : "jobs/"+encodeURIComponent(jobId);
  return "/api/workspace/"+base+"/messages/"+encodeURIComponent(resultId);
}

function fullMessageRawHref(jobId: string, resultId: string): string {
  if (jobId.startsWith("project:")) return "/api/workspace/projects/" + encodeURIComponent(jobId.slice(8)) + "/sources/" + encodeURIComponent(resultId) + "/raw";
  return messagePath(jobId,resultId)+"/raw";
}

function mailIssueLabel(issue: string | { code: string; message?: string }): string {
  const code = (typeof issue === "string" ? issue : issue.code).toLowerCase();
  if (code === "screening_html_body_size_limit") return "原始排版内容过大，已切换为纯文字；可下载原始邮件查看。";
  if (["screening_html_charset_invalid", "screening_html_charset_unknown", "screening_html_decode_replacement"].includes(code)) return "原邮件的文字编码不完整，部分字符可能无法准确显示。";
  if (code === "screening_html_body_unreadable") return "原始排版无法读取，已提供纯文字内容。";
  if (code.startsWith("screening_inline_image_")) return "部分内嵌图片无法显示，可下载原始邮件查看。";
  if (code === "text_truncated_size_limit") return "邮件正文超过展示长度，已截断；请下载原始邮件核对完整内容。";
  if (code === "parsecore_fallback") return "部分附件深度解析未完成，已尝试基础提取。请核对附件状态。";
  if (code === "attachment_partial") return "部分附件未完整提取，请核对原件。";
  if (code.startsWith("excel_")) return code.endsWith("_limit")?"Excel 表格超出读取范围，请下载原件核对。":"未能读取 Excel 表格中的文字，请下载原件核对。";
  if (code === "needs_ocr" || code.endsWith("_needs_ocr")) return "附件是扫描件或图片，未提取出可搜索的文字。";
  if (code === "unsupported") return "部分附件格式暂不支持文字提取。";
  if (code === "extracted") return "邮件文字内容已提取。";
  return "部分内容未能转换为文字，可下载原始邮件核对";
}

function attachmentStatusLabel(status: string): string {
  const normalized = status.toLowerCase();
  if (["read", "ready", "available", "success", "completed", "text_extracted", "extracted"].includes(normalized)) return "已提取附件文字";
  if (normalized === "needs_ocr") return "扫描件或图片，未提取文字";
  if (normalized === "partial") return "仅提取部分内容";
  if (normalized === "unreadable") return "未识别到可用文字";
  if (normalized === "truncated" || normalized === "text_truncated_size_limit") return "附件文字过长，已截断";
  if (["failed", "error", "unavailable"].includes(normalized)) return "未能提取附件文字";
  if (["unsupported", "not_supported"].includes(normalized)) return "暂不支持提取文字";
  return "部分内容未能转换为文字，可下载原始邮件核对";
}

function attachmentTypeLabel(mime: string): string {
  const normalized = mime.toLowerCase();
  if (normalized === "application/pdf") return "PDF 文档";
  if (normalized === "text/plain") return "文本文件";
  if (normalized.includes("wordprocessingml") || normalized === "application/msword") return "Word 文档";
  if (normalized.includes("spreadsheetml") || normalized === "application/vnd.ms-excel") return "Excel 表格";
  if (normalized.includes("presentationml") || normalized === "application/vnd.ms-powerpoint") return "PowerPoint 演示文稿";
  if (normalized.startsWith("image/")) return "图片";
  if (normalized.startsWith("text/")) return "文本文件";
  return "附件文件";
}

function JobPanel(props: {
  job: ResumeScreeningJob;
  jobs: ResumeScreeningJob[];
  availableFolders: Array<{ name: string; folder_ref: string }>;
  orderedResults: ResumeScreeningResult[];
  page: number;
  onPageChange: (page: number) => void;
  query: string;
  groupFilter: string;
  busy: boolean;
  canCancel: boolean;
  canRetry: boolean;
  coverageWarning: boolean;
  onSelect: (id: string) => void;
  onQueryChange: (value: string) => void;
  onGroupChange: (value: string) => void;
  onCancel: () => void;
  onRetry: () => void;
  onOpenMessage: (jobId: string, resultId: string) => void;
}) {
  const { job } = props;
  const listTop = useRef<HTMLDivElement>(null);
  const count = props.orderedResults.length;
  const pages = Math.ceil(count / RESULTS_PER_PAGE);
  const page = Math.min(props.page, Math.max(1, pages));
  const start = (page - 1) * RESULTS_PER_PAGE;
  const changePage = (next: number) => {
    props.onPageChange(next);
    listTop.current?.scrollIntoView?.({block:"start"});
  };
  const pagination = pages > 1 && (
    <div className="screening-pages">
      <span aria-live="polite">{start + 1}–{Math.min(start + RESULTS_PER_PAGE, count)} / {count} 条</span>
      <button type="button" disabled={page===1} onClick={()=>changePage(page-1)}>上一页</button>
      <select aria-label="跳至结果页" value={page} onChange={e=>changePage(Number(e.target.value))}>
        {Array.from({length:pages}, (_,index)=><option key={index} value={index+1}>第 {index+1} 页</option>)}
      </select>
      <button type="button" disabled={page===pages} onClick={()=>changePage(page+1)}>下一页</button>
    </div>
  );
  const total = job.progress.total;
  const percentage = total && total > 0 ? Math.min(100, Math.round((job.progress.scanned / total) * 100)) : null;
  const running = ACTIVE_STATUSES.has(job.status);
  const resultsReady = ["completed", "partial", "failed", "cancelled", "interrupted"].includes(job.status);
  return (
    <>
      <section className="resume-screening__panel resume-screening__job-overview" aria-labelledby="resume-screening-job-heading">
        <div className="resume-screening__job-head">
          <div>
            <p className="resume-screening__eyebrow">本次筛选</p>
            <h2 id="resume-screening-job-heading">{statusTitle(job.status)}</h2>
            <p className="resume-screening__job-date">{formatDate(job.created_at)} · {folderListLabel(job.criteria.folders, props.availableFolders)} · 成本核算 · {job.criteria.residence} · ¥{formatAmount(job.criteria.salary_min)}–¥{formatAmount(job.criteria.salary_max)}/月</p>
          </div>
          <div className="resume-screening__job-actions">
            <StatusDot state={job.status === "completed" ? "ready" : job.status === "partial" || job.status === "failed" ? "warning" : job.status === "cancelled" || job.status === "interrupted" ? "muted" : "working"} label={statusLabel(job.status)} />
            {props.canCancel ? <button className="resume-screening__button resume-screening__button--quiet" type="button" disabled={props.busy} onClick={props.onCancel}>停止筛选</button> : null}
            {props.canRetry ? <button className="resume-screening__button resume-screening__button--secondary" type="button" disabled={props.busy} onClick={props.onRetry}>重新筛选</button> : null}
          </div>
        </div>
        {running ? (
          <div className="resume-screening__progress" role="status" aria-live="polite">
            <div className="resume-screening__progress-top"><strong>{stageLabel(job.progress.stage)}</strong><span>{job.progress.scanned} / {total ?? "…"} 封已扫描</span></div>
            {percentage === null ? <div className="resume-screening__progress-track is-indeterminate"><span /></div> : <progress className="resume-screening__progress-track" value={job.progress.scanned} max={total ?? 1} aria-label="邮件扫描进度" />}
            <div className="resume-screening__progress-bottom"><span>已分析 {job.progress.processed} 封</span><span>识别到 {job.progress.candidates} 份简历</span></div>
          </div>
        ) : null}
        {job.status === "failed" ? <div className="resume-screening__job-error" role="alert"><strong>筛选未完成</strong><span>{jobFailureMessage(job.error_code)}</span></div> : null}
        {job.status === "cancelled" ? <p className="resume-screening__job-state">筛选已停止。已读取的结果仍可查看；重新筛选会新建一轮任务。</p> : null}
        {job.status === "interrupted" ? <p className="resume-screening__job-state">这次筛选因服务中断而结束。可重新筛选。</p> : null}
        <div className="resume-screening__metrics" aria-label="筛选汇总">
          <Metric value={job.progress.scanned} label="扫描邮件" />
          <Metric value={job.progress.processed} label="已分析" />
          <Metric value={job.progress.candidates} label="简历邮件" />
          <Metric value={job.results.length} label="筛选结果" />
        </div>
      </section>

      {props.coverageWarning ? <CoverageNotice coverage={job.coverage} availableFolders={props.availableFolders} /> : null}

      <section className="resume-screening__panel resume-screening__results" aria-labelledby="resume-screening-results-heading">
        <div ref={listTop} className="resume-screening__results-header">
          <div><p className="resume-screening__eyebrow">工作台内整理</p><h2 id="resume-screening-results-heading">候选结果 <span>{job.results.length}</span></h2></div>
          {props.jobs.length > 1 ? <label className="resume-screening__history-label">筛选记录
            <select value={job.id} onChange={(event) => props.onSelect(event.target.value)} aria-label="选择筛选记录">
              {props.jobs.map((item) => <option key={item.id} value={item.id}>{formatDate(item.created_at)} · {statusLabel(item.status)}</option>)}
            </select>
          </label> : null}
        </div>
        {job.results.length ? (
          <div className="resume-screening__filters">
            <label className="resume-screening__search">搜索结果
              <span aria-hidden="true">⌕</span><input type="search" value={props.query} onChange={(event) => props.onQueryChange(event.target.value)} placeholder="姓名、邮件主题或证据" />
            </label>
            <label className="resume-screening__group-filter">结果分组
              <select value={props.groupFilter} onChange={(event) => props.onGroupChange(event.target.value)}>
                <option>全部分组</option>{RESULT_GROUPS.map((group) => <option key={group}>{group}</option>)}
              </select>
            </label>
          </div>
        ) : null}
        {pagination}
        {count ? (
          <div className="resume-screening__candidate-list">
            {props.orderedResults.slice(start, start + RESULTS_PER_PAGE).map((result) => <CandidateCard key={result.id} jobId={job.id} result={result} availableFolders={props.availableFolders} onOpenMessage={props.onOpenMessage} />)}
          </div>
        ) : job.results.length ? (
          <div className="resume-screening__empty-results" role="status"><span aria-hidden="true">⌕</span><strong>没有符合条件的结果</strong><p>试试调整搜索文字或分组筛选。</p></div>
        ) : resultsReady ? (
          <div className="resume-screening__empty-results" role="status"><span aria-hidden="true">✦</span><strong>{job.status === "completed" ? "这次没有识别到简历邮件" : "当前没有可展示的筛选结果"}</strong><p>{job.status === "completed" ? "可以在对话中补充或调整筛选条件，再发送新的请求。" : "如需继续，可以在对话中重新描述筛选要求。邮件内容不会被修改。"}</p></div>
        ) : (
          <div className="resume-screening__waiting-results" role="status"><span className="resume-screening__spinner" aria-hidden="true" /><strong>结果会显示在这里</strong><p>筛选过程中会逐步展示已完成的邮件分析。</p></div>
        )}
        {pagination}
        {job.results.length > 0 && job.status === "partial" ? <p className="resume-screening__partial-note">本次结果存在覆盖缺口或待复核项，请查看上方提示；未完成分析的邮件已单独标记。</p> : null}
      </section>

      {job.coverage.length ? <CoverageDetails coverage={job.coverage} availableFolders={props.availableFolders} /> : null}
    </>
  );
}

function CandidateCard({ jobId, result, availableFolders, onOpenMessage }: { jobId: string; result: ResumeScreeningResult; availableFolders: Array<{ name: string; folder_ref: string }>; onOpenMessage: (jobId: string, resultId: string) => void }) {
  const status = result.status === "reviewed" ? "已整理" : result.status === "needs_review" ? "需要复核" : "待重试";
  const analysisIncomplete = result.status === "error";
  return (
    <article className={`resume-screening__candidate ${result.status === "error" ? "is-error" : ""}`}>
      <div className="resume-screening__candidate-heading">
        <div className="resume-screening__candidate-avatar" aria-hidden="true">{result.name.trim().charAt(0) || "简"}</div>
        <div className="resume-screening__candidate-title"><h3>{result.name || "未识别姓名"}</h3><p>{result.residence || (analysisIncomplete ? "尚未完成分析" : "邮件中未识别到现居区域信息")}</p></div>
        <span className="resume-screening__group-tag">{result.group}</span>
        <span className={`resume-screening__review-status ${result.status}`}>{status}</span>
      </div>
      <div className="resume-screening__evidence-grid">
        {result.residence_evidence ? <EvidenceBlock label="居住区域依据" value={result.residence_evidence} fallback="" /> : null}
        <EvidenceBlock label="月薪依据" value={result.salary_evidence} fallback={analysisIncomplete ? "尚未完成分析，暂无法确认月薪信息。" : "邮件中未识别到明确的月薪信息。"} />
        <EvidenceBlock label="成本核算经验" value={result.cost_evidence} fallback={analysisIncomplete ? "尚未完成分析，暂无法确认成本核算经验。" : "暂未识别到明确的成本核算经历依据。"} />
      </div>
      {result.followup ? <p className="resume-screening__followup"><span>建议确认</span>{result.followup}</p> : null}
      {result.notes.length ? <ul className="resume-screening__notes">{result.notes.map((note, index) => <li key={`${index}:${note}`}>{note}</li>)}</ul> : null}
      <details className="resume-screening__source">
        <summary>查看原始邮件依据</summary>
        <dl>
          <div><dt>主题</dt><dd>{result.source.subject || "（无主题）"}</dd></div>
          <div><dt>文件夹 / 邮件编号</dt><dd>{folderDisplayName(result.source.folder, availableFolders)} · {result.source.uid}</dd></div>
          <div><dt>收到时间</dt><dd>{formatDate(result.source.date)}</dd></div>
        </dl>
        <p>以上判断来自邮件中列出的信息；请结合原始邮件人工复核。</p>
        <button className="resume-screening__button resume-screening__button--secondary" type="button" onClick={() => onOpenMessage(jobId, result.id)}>查看完整邮件</button>
      </details>
    </article>
  );
}

function EvidenceBlock({ label, value, fallback }: { label: string; value: string; fallback: string }) {
  return <div className="resume-screening__evidence"><span>{label}</span><p>{value ? displayEvidenceText(value) : fallback}</p></div>;
}

function displayEvidenceText(value: string): string {
  return value.replace(/\[(?:年龄|性别)不参与筛选\]/g, "[个人信息已省略]");
}

function CoverageNotice({ coverage, availableFolders }: { coverage: ResumeScreeningCoverage[]; availableFolders: Array<{ name: string; folder_ref: string }> }) {
  const incomplete = coverage.filter((item) => !item.complete || item.gaps.length > 0 || item.visible_count < item.reported_total);
  return (
    <section className="resume-screening__coverage-warning" role="status" aria-labelledby="resume-screening-coverage-heading">
      <span className="resume-screening__coverage-icon" aria-hidden="true">!</span>
      <div><h2 id="resume-screening-coverage-heading">邮件覆盖不完整，结果可能不包含全部简历</h2>
        <p>{incomplete.map((item) => `${folderDisplayName(item.folder, availableFolders)}：已发现 ${item.visible_count} / ${item.reported_total} 封，已读取 ${item.read_count} 封`).join("；")}</p>
        {incomplete.some((item) => item.gaps.length > 0) ? <ul>{incomplete.flatMap((item) => item.gaps.map((gap, index) => <li key={`${item.folder}:${index}`}>{folderDisplayName(item.folder, availableFolders)}：{gapLabel(gap)}</li>))}</ul> : null}
        <p>请先查看覆盖情况，再决定是否依据本次结果跟进。</p>
      </div>
    </section>
  );
}

function CoverageDetails({ coverage, availableFolders }: { coverage: ResumeScreeningCoverage[]; availableFolders: Array<{ name: string; folder_ref: string }> }) {
  return (
    <details className="resume-screening__coverage-details">
      <summary>查看邮件扫描范围</summary>
      <div className="resume-screening__coverage-table-wrap" tabIndex={0} aria-label="邮件扫描范围">
        <table>
          <thead><tr><th scope="col">文件夹</th><th scope="col">发现邮件</th><th scope="col">已读取</th><th scope="col">覆盖情况</th></tr></thead>
          <tbody>{coverage.map((item) => {
            const complete = item.complete && item.gaps.length === 0 && item.visible_count >= item.reported_total;
            return <tr key={item.folder}><th scope="row">{folderDisplayName(item.folder, availableFolders)}</th><td>{item.visible_count} / {item.reported_total}</td><td>{item.read_count}</td><td>{complete ? "当前可见邮件已覆盖" : item.gaps.length ? gapSummary(item.gaps) : "邮件数量不一致，存在未覆盖邮件"}</td></tr>;
          })}</tbody>
        </table>
      </div>
    </details>
  );
}

function ScreeningLoading({ className }: { className: string }) {
  return <main className={`resume-screening resume-screening--state ${className}`.trim()} aria-busy="true"><div className="resume-screening__state-card"><span className="resume-screening__spinner" aria-hidden="true" /><h1>正在打开邮件工作台</h1><p>{isHosted() ? "正在加载邮件和项目。" : "正在确认本机登录状态。"}</p></div></main>;
}

function ScreeningAccessState({ className, onRetry }: { className: string; onRetry: () => void }) {
  return <main className={`resume-screening resume-screening--state ${className}`.trim()}><div className="resume-screening__state-card"><div className="resume-screening__state-icon" aria-hidden="true">↗</div><p className="resume-screening__eyebrow">MAILHUB 本机工作台</p><h1>需要从本机启动器打开</h1><p>当前页面没有有效的登录状态。请回到 MailHub 本地启动器，重新打开邮件工作台。</p><button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={onRetry}>重新检查登录状态</button></div></main>;
}

function ScreeningServiceFailure({ className, message, onRetry }: { className: string; message: string; onRetry: () => void }) {
  return <main className={`resume-screening resume-screening--state ${className}`.trim()}><div className="resume-screening__state-card"><div className="resume-screening__state-icon is-warning" aria-hidden="true">!</div><p className="resume-screening__eyebrow">{isHosted() ? "MailHub" : "MAILHUB 本机工作台"}</p><h1>工作台暂时无法连接</h1><p>{message}</p><button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={onRetry}>重新连接</button>{isHosted() && <AccountButton disabled={false}/>}</div></main>;
}

function StatusDot({ state, label }: { state: "ready" | "missing" | "warning" | "working" | "muted"; label: string }) {
  return <span className={`resume-screening__status ${state}`}><i aria-hidden="true" />{label}</span>;
}

function Metric({ value, label }: { value: number; label: string }) {
  return <div className="resume-screening__metric"><strong>{formatAmount(value)}</strong><span>{label}</span></div>;
}

function formatDate(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value || "时间未提供";
  return new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(date);
}

function formatAmount(value: number): string {
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 }).format(value);
}

function isUnauthorized(error: unknown): boolean {
  return error instanceof ResumeScreeningRequestError && error.status === 401;
}

function gatewayResponseReady(value: unknown): boolean {
  return value !== null && typeof value === "object" && "status" in value && value.status === "ready";
}

function showActionError(error: unknown, setNotice: (message: string) => void, setSessionState: (state: "loading" | "ready" | "unauthenticated" | "failed") => void, fallback: string) {
  if (isUnauthorized(error)) setSessionState("unauthenticated");
  const code = error instanceof ResumeScreeningRequestError ? error.code : null;
  if (isHosted() && (code === "imap_host_unconfigured" || code === "smtp_host_unconfigured")) {
    setNotice("请核对 IMAP 和 SMTP 服务器地址。在线工作台仅支持可从公网访问的邮箱服务器。");
    return;
  }
  if (code === "imap_host_unconfigured" || code === "mailbox_servers_incomplete") {
    setNotice("无法自动识别邮箱服务商。请填写自定义 IMAP 和 SMTP 服务器。");
    return;
  }
  if (code === "mailbox_provider_mismatch") {
    setNotice("自定义服务器与邮箱服务商不匹配。请核对地址，或改用自动识别。");
    return;
  }
  if (code?.startsWith("smtp_")) {
    setNotice(smtpProblem(code));
    return;
  }
  if (code === "mail_selection_changed" || code === "screening_message_not_found") {
    setNotice("所选邮件已不可用。请刷新邮件列表并重新选择。");
    return;
  }
  if (code === "project_assignment_changed") {
    setNotice("邮件已有其他归属。请在项目汇总中核对归属后再应用。");
    return;
  }
  if (code === "project_source_unavailable") {
    setNotice("无法读取归档原件。请重新打开邮件后再应用。");
    return;
  }
  if (code === "mail_outbox_recipient_invalid") {
    setNotice("无法识别有效的回复地址，请核对原邮件的发件人和回复地址。");
    return;
  }
  if (code === "chat_thread_changed" || code === "chat_thread_not_found") {
    setNotice("其他页面已切换或修改对话，请先复制未发送的内容，再刷新工作台。");
    return;
  }
  if (code === "organize_busy") {
    setNotice("已有整理任务正在运行，请先在原对话查看进度或停止整理。");
    return;
  }
  if (code === "chat_busy") {
    setNotice("当前消息还在处理，完成后再切换对话。");
    return;
  }
  if (code === "gateway_unavailable" || code === "model_unavailable") {
    setNotice("AI 服务暂不可用。请检查已保存的服务地址、模型和密钥后重试。");
    return;
  }
  if (code?.startsWith("model_gateway_")) {
    setNotice("AI 服务暂不可用。请检查服务地址、模型和密钥后重试。");
    return;
  }
  if (code === "screening_job_active") {
    setNotice("当前已有筛选任务运行中，请等待结束或停止当前任务后再发送筛选请求。");
    return;
  }
  if (code === "mailbox_not_connected") {
    setNotice("请先连接邮箱后再发送筛选请求。");
    return;
  }
  if (code === "folder_not_available") {
    setNotice("该邮件文件夹当前不可用。请在筛选描述中指定邮箱可见的文件夹，再重试。");
    return;
  }
  if (code === "screening_account_changed") {
    setNotice("邮箱账号已更换。请核对当前邮箱连接后再发送筛选请求。");
    return;
  }
  if (code === "outbox_busy") {
    setNotice("邮件正在发送，暂时不能更改邮箱连接。请等待发送结束后重试。");
    return;
  }
  if (code === "request_invalid") {
    setNotice("提交信息未通过校验。请检查邮箱连接、AI 服务配置和筛选描述后重试。");
    return;
  }
  setNotice(isUnauthorized(error) ? "登录状态已过期。请从 MailHub 本地启动器重新打开工作台。" : fallback);
}

function replaceJob(current: ResumeScreeningJob[], next: ResumeScreeningJob): ResumeScreeningJob[] {
  return [next, ...current.filter((item) => item.id !== next.id)].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
}

function replaceOutboxRecord(current: OutboxRecord[], next: OutboxRecord): OutboxRecord[] {
  return [next, ...current.filter((item) => item.id !== next.id)].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
}

function readSessionTokenFromFragment(): string | null {
  if (typeof window === "undefined" || !window.location.hash) return null;
  const fragment = window.location.hash.slice(1);
  const params = new URLSearchParams(fragment);
  const token = params.get("token") ?? params.get("login");
  return token && token.length <= 2000 ? token : null;
}

function removeFragmentFromAddressBar() {
  window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}`);
}

// Health is process-local. A restart clears the probe, not the saved model.
function gatewayConfigured(gateway?: ResumeScreeningGateway): boolean {
  return gateway?.status === "ready" || (gateway?.status === "unknown" && !!gateway.model?.trim());
}

function gatewayLabel(value: ResumeScreeningGatewayStatus | undefined): string {
  if (value === "ready") return "已就绪";
  if (value === "unavailable") return "暂不可用";
  if (value === "unconfigured") return "未配置";
  return "待检查";
}

function statusLabel(value: ResumeScreeningJobStatus): string {
  const labels: Record<ResumeScreeningJobStatus, string> = {
    queued: "等待中", running: "进行中", completed: "已完成", partial: "部分完成", failed: "未完成", cancelled: "已停止", interrupted: "已中断",
  };
  return labels[value];
}

function statusTitle(value: ResumeScreeningJobStatus): string {
  const titles: Record<ResumeScreeningJobStatus, string> = {
    queued: "任务已排队", running: "正在筛选简历", completed: "筛选已完成", partial: "筛选部分完成", failed: "筛选未完成", cancelled: "筛选已停止", interrupted: "筛选中断",
  };
  return titles[value];
}

function stageLabel(stage: string): string {
  if (stage === "正在取消" || stage.toLowerCase() === "cancel_requested") return "正在停止当前任务";
  const labels: Record<string, string> = {
    queued: "等待执行", "等待扫描": "等待执行", listing: "读取收件箱", scanning: "扫描邮件", "扫描邮件": "扫描邮件", reading: "读取邮件内容", analyzing: "分析简历", "分析简历": "分析简历", grouping: "整理筛选结果", "识别应聘邮件": "识别应聘邮件", completed: "筛选完成", "筛选完成": "筛选完成", "筛选完成，部分内容待确认": "整理可用结果", "筛选中断，可重试": "筛选中断，可重试",
  };
  return labels[stage.toLowerCase()] ?? "筛选进行中";
}

function folderLabel(folder: string): string {
  return folder.replace(/^["']|["']$/g, "").toUpperCase() === "INBOX" ? "收件箱" : folder;
}

function folderNameLabel(name: string): string {
  return name.toUpperCase() === "INBOX" ? "收件箱" : name;
}

function folderDisplayName(folderRef: string, availableFolders: Array<{ name: string; folder_ref: string }>): string {
  const folder = availableFolders.find((item) => item.folder_ref === folderRef);
  return folder ? folderNameLabel(folder.name) : folderLabel(folderRef);
}

function folderListLabel(folderRefs: string[], availableFolders: Array<{ name: string; folder_ref: string }>): string {
  if (!folderRefs.length) return "未选择文件夹";
  return folderRefs.map((ref) => folderDisplayName(ref, availableFolders)).join("、");
}

function gapSummary(gaps: string[]): string {
  return gaps.map(gapLabel).join("；");
}

function gapLabel(gap: string): string {
  const code = gap.trim().toLowerCase();
  if (code === "provider_limit" || code === "message_limit") return "邮件服务返回数量有限，部分邮件可能未扫描。";
  if (code === "content_unavailable" || code === "read_failed") return "部分邮件内容未能读取。";
  if (code === "partial_fetch" || code === "page_incomplete") return "邮件列表未完整返回。";
  if (/^[a-z0-9_]+$/.test(code)) return "部分邮件未能完整覆盖。";
  return gap;
}

function jobFailureMessage(code: string | null): string {
  if (code?.startsWith("model_gateway_") || code === "gateway_unavailable" || code === "model_unavailable") return "AI 服务暂时不可用。请检查 AI 服务配置后重新筛选。";
  if (code === "mailbox_disconnected" || code === "mailbox_credential_unavailable" || code === "mailbox_not_connected") return "邮箱连接已失效。请重新连接邮箱后再试。";
  if (code === "folder_not_available") return "指定的邮件文件夹当前不可用。请在筛选描述中使用邮箱可见的文件夹名称。";
  if (code === "read_failed" || code === "mail_read_failed") return "部分邮件未能读取。请检查邮箱状态后重新筛选。";
  return "请检查邮箱和 AI 服务状态后重新筛选。已读取的邮件不会被修改。";
}
