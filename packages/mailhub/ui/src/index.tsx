import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";

import {
  type MailHubInboxFilterKey,
  type MailHubMessageOverrides,
  type MailHubMessages,
  interpolate,
  resolveMessages,
} from "./i18n.js";

// A host that ships its own locale bundle needs the contract, not a fork of it.
export {
  enUS,
  interpolate as interpolateMessage,
  messageKeys,
  REQUIRED_PLACEHOLDERS,
  resolveMessages,
  validateMessages,
  zhCN,
} from "./i18n.js";
export type {
  MailHubInboxFilterKey,
  MailHubMessageOverrides,
  MailHubMessages,
} from "./i18n.js";

export { ResumeScreeningWorkspace, resumeScreeningApi } from "./resume-screening.js";
export type {
  ResumeScreeningAccount,
  ResumeScreeningAttachment,
  ResumeScreeningChatMessage,
  ResumeScreeningClient,
  ResumeScreeningCoverage,
  ResumeScreeningCriteria,
  ResumeScreeningFullMessage,
  ResumeScreeningGateway,
  ResumeScreeningJob,
  ResumeScreeningJobStatus,
  ResumeScreeningResult,
  ResumeScreeningStatus,
  ResumeScreeningWorkspaceProps,
} from "./resume-screening.js";

export interface MailHubUiConnection {
  connection_id: string;
  provider: string;
  email_address: string;
  status: string;
  revision: number;
  granted_scopes?: string[];
  content_mode?: string;
  sync_state?: string;
  last_sync_at?: string | null;
  error_code?: string | null;
}

export interface MailHubUiThread {
  thread_id: string;
  connection_id: string;
  provider?: string;
  account_email?: string;
  normalized_subject: string;
  participant_addresses: string[];
  latest_at: string;
  message_count: number;
  revision: number;
  labels?: string[];
  unread?: boolean;
  important?: boolean;
  has_attachment?: boolean;
  project_hint?: string | null;
  candidate_count?: number;
}

export interface MailHubUiThreadPage {
  data: MailHubUiThread[];
  next_cursor: string | null;
  has_more: boolean;
}

export type MailHubInboxFilter = MailHubInboxFilterKey;

export interface MailHubUiMessage {
  message_id: string;
  thread_id: string;
  sender_address: string;
  recipient_addresses: string[];
  cc_addresses?: string[];
  bcc_addresses?: string[];
  reply_to_addresses?: string[];
  subject: string;
  received_at: string;
  attachment_count?: number;
  source_locator?: Record<string, unknown> | null;
}

export interface MailHubUiCandidate {
  candidate_id: string;
  candidate_type: string;
  state: string;
  revision: number;
  title?: string;
  summary?: string;
  confidence?: number | null;
  source_refs?: Array<Record<string, unknown>>;
  risk_flags?: string[];
}

export interface MailHubUiThreadDetail {
  thread: MailHubUiThread;
  messages: MailHubUiMessage[];
  content_policy: string;
}

export interface MailHubUiDraft {
  draft_id: string;
  connection_id?: string;
  revision: number;
  status: string;
  subject: string;
  recipient_addresses: string[];
  cc_addresses: string[];
  bcc_addresses: string[];
  content_sha256: string;
  recipient_digest?: string;
}

export interface MailHubUiDraftSendConfirmation {
  confirmationRef: string;
}

export interface MailHubUiClient {
  listConnections(): Promise<MailHubUiConnection[]>;
  listThreads(options?: { query?: string; limit?: number; connectionId?: string }): Promise<MailHubUiThread[]>;
  listThreadPage?(options?: { cursor?: string | null; limit?: number; connectionId?: string; unread?: boolean; important?: boolean; attachment?: boolean; project?: boolean; candidate?: boolean }): Promise<MailHubUiThreadPage>;
  getThread(threadId: string): Promise<MailHubUiThreadDetail>;
  getMessageContent(messageId: string): Promise<string>;
  listCandidates(): Promise<MailHubUiCandidate[]>;
  reviewCandidate(input: { candidateId: string; approved: boolean; expectedRevision: number; reviewReason?: string }): Promise<unknown>;
  enqueueSync(connectionId: string): Promise<unknown>;
  createDraft(input: { connectionId: string; threadId?: string | null; to: string[]; cc: string[]; subject: string; body: string }): Promise<MailHubUiDraft>;
  /** Host-controlled approval. Return a reference bound to this saved draft and current principal. */
  confirmDraftSend?(draft: MailHubUiDraft): Promise<MailHubUiDraftSendConfirmation>;
  sendDraft(input: { draftId: string; expectedRevision: number; contentSha256: string; recipientDigest: string; confirmationRef: string }): Promise<unknown>;
}

export interface MailHubWorkspaceProps {
  client: MailHubUiClient;
  identityLabel?: string;
  className?: string;
  initialTab?: "inbox" | "candidates" | "connections";
  initialInboxFilter?: MailHubInboxFilter;
  /**
   * Level of the workspace's own heading.  A host that already renders a page
   * `<h1>` (or mounts `MailHubStandalone`) passes 2 so the document keeps a
   * single top-level heading and an unbroken heading order.
   */
  headingLevel?: 1 | 2 | 3;
  /** Built-in locale tag: `zh-CN` (default) or `en-US`. */
  locale?: string;
  /** Partial or complete bundle overriding the resolved locale. */
  messages?: MailHubMessageOverrides;
  onError?: (error: unknown) => void;
}

type Tab = NonNullable<MailHubWorkspaceProps["initialTab"]>;
type HeadingTag = "h1" | "h2" | "h3" | "h4" | "h5" | "h6";

const TAB_ORDER: readonly Tab[] = ["inbox", "candidates", "connections"];
const PANEL_ID = "mailhub-view-panel";

function headingTag(level: number): HeadingTag {
  const clamped = Math.min(6, Math.max(1, Math.round(level)));
  return `h${clamped}` as HeadingTag;
}

/**
 * Host-neutral MailHub workspace.  It deliberately uses only client-injected
 * contracts so it can be embedded in any router, session and design system.  It
 * renders text from an injectable locale bundle, exposes a real ARIA tab widget
 * with roving tabindex and arrow-key navigation, and lets the host pick the
 * heading level so embedding never breaks the document outline.
 */
export function MailHubWorkspace({
  client,
  identityLabel,
  className = "",
  initialTab = "inbox",
  initialInboxFilter = "all",
  headingLevel = 1,
  locale,
  messages,
  onError,
}: MailHubWorkspaceProps) {
  const text = useMemo(() => resolveMessages(locale, messages), [locale, messages]);
  const [tab, setTab] = useState<Tab>(initialTab);
  const [connections, setConnections] = useState<MailHubUiConnection[]>([]);
  const [threads, setThreads] = useState<MailHubUiThread[]>([]);
  const [threadPage, setThreadPage] = useState<MailHubUiThreadPage | null>(null);
  const [inboxFilter, setInboxFilter] = useState<MailHubInboxFilter>(initialInboxFilter);
  const [accountId, setAccountId] = useState("");
  const [compose, setCompose] = useState<{ threadId?: string; connectionId: string; subject: string } | null>(null);
  const [candidates, setCandidates] = useState<MailHubUiCandidate[]>([]);
  const [detail, setDetail] = useState<MailHubUiThreadDetail | null>(null);
  const [content, setContent] = useState<{ messageId: string; body: string } | null>(null);
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const tabRefs = useRef<Partial<Record<Tab, HTMLButtonElement | null>>>({});
  const pendingRequests = useRef(0);
  const actionPending = useRef(false);
  const inboxRequest = useRef(0);
  const threadRequest = useRef(0);
  const contentRequest = useRef(0);

  const Heading = headingTag(headingLevel);
  const cardHeading = headingTag(headingLevel + 1);
  const tabId = (value: Tab) => `mailhub-tab-${value}`;

  const beginLoading = () => {
    pendingRequests.current += 1;
    setLoading(true);
  };
  const endLoading = () => {
    pendingRequests.current = Math.max(0, pendingRequests.current - 1);
    if (pendingRequests.current === 0) setLoading(false);
  };

  const reportError = (reason: unknown) => {
    setError(reason);
    onError?.(reason);
  };
  const selectTab = (value: Tab, moveFocus = false) => {
    setTab(value);
    if (moveFocus) tabRefs.current[value]?.focus();
  };
  const handleTabKeys = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let next: Tab | null = null;
    if (event.key === "ArrowRight") next = TAB_ORDER[(index + 1) % TAB_ORDER.length];
    else if (event.key === "ArrowLeft") next = TAB_ORDER[(index - 1 + TAB_ORDER.length) % TAB_ORDER.length];
    else if (event.key === "Home") next = TAB_ORDER[0];
    else if (event.key === "End") next = TAB_ORDER[TAB_ORDER.length - 1];
    if (next !== null) {
      event.preventDefault();
      selectTab(next, true);
    }
  };
  const refresh = async (requestedFilter: MailHubInboxFilter = inboxFilter, requestedAccountId = accountId) => {
    const request = ++inboxRequest.current;
    beginLoading();
    try {
      const listPage = client.listThreadPage;
      const [nextConnections, nextThreads, nextCandidates] = await Promise.all([
        client.listConnections(),
        listPage && !query.trim()
          ? listPage({ limit: 100, connectionId: requestedAccountId || undefined, ...filterOptions(requestedFilter) })
          : client.listThreads({ query: query.trim() || undefined, limit: 100, connectionId: requestedAccountId || undefined }),
        client.listCandidates(),
      ]);
      if (request !== inboxRequest.current) return;
      setConnections(nextConnections);
      if (!Array.isArray(nextThreads) && "data" in nextThreads && Array.isArray(nextThreads.data)) {
        setThreads(nextThreads.data);
        setThreadPage(nextThreads);
      } else {
        setThreads(Array.isArray(nextThreads) ? nextThreads : []);
        setThreadPage(null);
      }
      setCandidates(nextCandidates);
      setError(null);
    } catch (reason) {
      if (request === inboxRequest.current) reportError(reason);
    } finally {
      endLoading();
    }
  };
  const replaceInbox = (requestedFilter: MailHubInboxFilter = inboxFilter, requestedAccountId = accountId) => {
    setThreads([]);
    setThreadPage(null);
    setDetail(null);
    setContent(null);
    ++threadRequest.current;
    ++contentRequest.current;
    void refresh(requestedFilter, requestedAccountId);
  };
  const loadMore = async () => {
    if (!client.listThreadPage || !threadPage?.has_more || !threadPage.next_cursor) return;
    const request = ++inboxRequest.current;
    beginLoading();
    try {
      const next = await client.listThreadPage({
        cursor: threadPage.next_cursor,
        limit: 100,
        connectionId: accountId || undefined,
        ...filterOptions(inboxFilter),
      });
      if (request !== inboxRequest.current) return;
      setThreads((current: MailHubUiThread[]) => [...current, ...next.data]);
      setThreadPage(next);
    } catch (reason) {
      if (request === inboxRequest.current) reportError(reason);
    } finally {
      endLoading();
    }
  };
  useEffect(() => { void refresh(); }, [client]); // eslint-disable-line react-hooks/exhaustive-deps

  const title = useMemo(
    () => (tab === "inbox" ? text.titleInbox : tab === "candidates" ? text.titleCandidates : text.titleConnections),
    [tab, text],
  );
  const openThread = async (thread: MailHubUiThread) => {
    const request = ++threadRequest.current;
    ++contentRequest.current;
    setDetail(null);
    setContent(null);
    try {
      beginLoading();
      const nextDetail = await client.getThread(thread.thread_id);
      if (request === threadRequest.current) setDetail(nextDetail);
    } catch (reason) {
      if (request === threadRequest.current) reportError(reason);
    } finally {
      endLoading();
    }
  };
  const openContent = async (messageId: string) => {
    const request = ++contentRequest.current;
    setContent(null);
    try {
      beginLoading();
      const body = await client.getMessageContent(messageId);
      if (request === contentRequest.current) setContent({ messageId, body });
    } catch (reason) {
      if (request === contentRequest.current) reportError(reason);
    } finally {
      endLoading();
    }
  };
  const runAction = async (action: () => Promise<unknown>) => {
    if (pendingRequests.current > 0 || actionPending.current) return;
    actionPending.current = true;
    beginLoading();
    try {
      await action();
      await refresh();
    } catch (reason) {
      reportError(reason);
    } finally {
      actionPending.current = false;
      endLoading();
    }
  };

  return (
    <section className={`mailhub-workspace ${className}`.trim()} aria-label={text.workspaceLabel} aria-busy={loading}>
      <header className="mailhub-workspace__header">
        <div><span className="mailhub-workspace__eyebrow">{text.eyebrow} · {identityLabel ?? text.identityFallback}</span><Heading>{title}</Heading><p>{text.subtitle}</p></div>
        <button type="button" onClick={() => replaceInbox()} disabled={loading}>{text.refresh}</button>
      </header>
      {error ? <div className="mailhub-workspace__alert" role="alert">{text.requestFailed}</div> : null}
      <div className="mailhub-workspace__tabs" role="tablist" aria-label={text.viewsLabel}>
        {TAB_ORDER.map((value, index) => (
          <button
            key={value}
            ref={(node) => { tabRefs.current[value] = node; }}
            id={tabId(value)}
            type="button"
            role="tab"
            aria-selected={tab === value}
            aria-controls={PANEL_ID}
            tabIndex={tab === value ? 0 : -1}
            onClick={() => selectTab(value)}
            onKeyDown={(event) => handleTabKeys(event, index)}
          >
            {value === "inbox" ? text.tabInbox : value === "candidates" ? interpolate(text.tabCandidates, { count: candidates.length }) : interpolate(text.tabConnections, { count: connections.length })}
          </button>
        ))}
      </div>
      <div id={PANEL_ID} role="tabpanel" aria-labelledby={tabId(tab)} tabIndex={-1}>
        {tab === "inbox" ? <Inbox text={text} cardHeading={cardHeading} connections={connections} accountId={accountId} onAccountChange={(value) => { setAccountId(value); setCompose(null); replaceInbox(inboxFilter, value); }} threads={filterThreads(threads, inboxFilter)} detail={detail} content={content} query={query} setQuery={setQuery} filter={inboxFilter} onFilterChange={(value) => { setInboxFilter(value); replaceInbox(value); }} onSearch={() => replaceInbox()} onLoadMore={() => void loadMore()} hasMore={threadPage?.has_more === true} loadingMore={loading} onThread={openThread} onContent={openContent} onCompose={() => setCompose({ connectionId: accountId || (connections.length === 1 ? connections[0].connection_id : ""), subject: "" })} onReply={() => { if (detail) setCompose({ threadId: detail.thread.thread_id, connectionId: detail.thread.connection_id, subject: /^re:/i.test(detail.thread.normalized_subject) ? detail.thread.normalized_subject : `Re: ${detail.thread.normalized_subject}` }); }} /> : null}
        {tab === "candidates" ? <Candidates text={text} cardHeading={cardHeading} client={client} candidates={candidates} busy={loading} onAction={runAction} /> : null}
        {tab === "connections" ? <Connections text={text} cardHeading={cardHeading} client={client} connections={connections} busy={loading} onAction={runAction} /> : null}
      </div>
      {compose ? <Composer key={`${compose.threadId ?? "new"}:${compose.connectionId}`} text={text} heading={cardHeading} client={client} connections={connections} context={compose} onClose={() => setCompose(null)} onError={reportError} /> : null}
    </section>
  );
}

function Inbox(props: { text: MailHubMessages; cardHeading: HeadingTag; connections: MailHubUiConnection[]; accountId: string; onAccountChange: (value: string) => void; threads: MailHubUiThread[]; detail: MailHubUiThreadDetail | null; content: { messageId: string; body: string } | null; query: string; setQuery: (value: string) => void; filter: MailHubInboxFilter; onFilterChange: (value: MailHubInboxFilter) => void; onSearch: () => void; onLoadMore: () => void; hasMore: boolean; loadingMore: boolean; onThread: (thread: MailHubUiThread) => void; onContent: (messageId: string) => void; onCompose: () => void; onReply: () => void }) {
  const { text, cardHeading: Heading } = props;
  return <div className="mailhub-workspace__inbox"><aside><div className="mailhub-workspace__inbox-tools"><label>{text.accountFilterLabel}<select value={props.accountId} onChange={(event) => props.onAccountChange(event.target.value)}><option value="">{text.allAccounts}</option>{props.connections.map((connection) => <option key={connection.connection_id} value={connection.connection_id}>{connection.email_address} · {connection.provider}</option>)}</select></label><button type="button" onClick={props.onCompose} disabled={!props.connections.length}>{text.newDraft}</button></div><form onSubmit={(event) => { event.preventDefault(); props.onSearch(); }}><input aria-label={text.searchLabel} value={props.query} onChange={(event) => props.setQuery(event.target.value)} placeholder={text.searchPlaceholder} /><button type="submit">{text.searchAction}</button></form><div className="mailhub-workspace__filters" role="group" aria-label={text.filtersLabel}>{(["all", "unread", "important", "attachments", "projects", "candidates"] as const).map((value) => <button key={value} type="button" aria-pressed={props.filter === value} onClick={() => props.onFilterChange(value)}>{filterLabel(value, text)}</button>)}</div>{props.threads.map((thread) => <button className="mailhub-workspace__thread" key={thread.thread_id} type="button" onClick={() => props.onThread(thread)}><strong>{thread.normalized_subject || text.noSubject}</strong><span>{thread.account_email ?? thread.provider ?? text.accountFallback} · {thread.participant_addresses.join(text.addressSeparator)}</span><small>{interpolate(text.messageCount, { count: thread.message_count })} · {formatDate(thread.latest_at, text.locale)}{thread.unread ? text.unreadSuffix : ""}{thread.has_attachment ? text.attachmentSuffix : ""}</small></button>)}{!props.threads.length ? <p role="status">{text.emptyThreads}</p> : null}{props.hasMore ? <button type="button" onClick={props.onLoadMore} disabled={props.loadingMore}>{props.loadingMore ? text.loading : text.loadMore}</button> : null}</aside><article className="mailhub-workspace__detail">{props.detail ? <><Heading>{props.detail.thread.normalized_subject}</Heading><button type="button" onClick={props.onReply}>{text.replyDraft}</button>{props.detail.messages.map((message) => <div className="mailhub-workspace__message" key={message.message_id}><button type="button" onClick={() => props.onContent(message.message_id)}><strong>{message.sender_address}</strong><span>{formatDate(message.received_at, text.locale)}</span></button><pre>{props.content?.messageId === message.message_id ? props.content.body : text.contentPlaceholder}</pre></div>)}</> : <p>{text.selectThread}</p>}</article></div>;
}

function filterOptions(filter: MailHubInboxFilter): { unread?: boolean; important?: boolean; attachment?: boolean; project?: boolean; candidate?: boolean } {
  return {
    unread: filter === "unread",
    important: filter === "important",
    attachment: filter === "attachments",
    project: filter === "projects",
    candidate: filter === "candidates",
  };
}

function filterThreads(threads: MailHubUiThread[], filter: MailHubInboxFilter): MailHubUiThread[] {
  if (filter === "all") return threads;
  return threads.filter((thread) => {
    if (filter === "unread") return thread.unread === true;
    if (filter === "important") return thread.important === true || thread.labels?.some((label) => label.toLowerCase() === "important");
    if (filter === "attachments") return thread.has_attachment === true || thread.labels?.some((label) => label.toLowerCase() === "attachment");
    if (filter === "projects") return Boolean(thread.project_hint) || thread.labels?.some((label) => ["project", "rfq", "audit"].includes(label.toLowerCase()));
    return (thread.candidate_count ?? 0) > 0;
  });
}

function filterLabel(filter: MailHubInboxFilter, text: MailHubMessages): string {
  return {
    all: text.filterAll,
    unread: text.filterUnread,
    important: text.filterImportant,
    attachments: text.filterAttachments,
    projects: text.filterProjects,
    candidates: text.filterCandidates,
  }[filter];
}

function parseAddresses(value: string): string[] {
  return value.split(/[,;\n]/).map((part) => part.trim()).filter(Boolean);
}

function sameAddresses(actual: string[], expected: string[]): boolean {
  return actual.length === expected.length && actual.every((address, index) => address.toLowerCase() === expected[index].toLowerCase());
}

function Composer(props: { text: MailHubMessages; heading: HeadingTag; client: MailHubUiClient; connections: MailHubUiConnection[]; context: { threadId?: string; connectionId: string; subject: string }; onClose: () => void; onError: (reason: unknown) => void }) {
  const { text, heading: Heading } = props;
  const [connectionId, setConnectionId] = useState(props.context.connectionId);
  const [to, setTo] = useState("");
  const [cc, setCc] = useState("");
  const [subject, setSubject] = useState(props.context.subject);
  const [body, setBody] = useState("");
  const [saved, setSaved] = useState<MailHubUiDraft | null>(null);
  const [busy, setBusy] = useState(false);
  const [queued, setQueued] = useState(false);
  const invalidate = () => { setSaved(null); setQueued(false); };
  const save = async () => {
    if (busy || !connectionId || !parseAddresses(to).length || !subject.trim() || !body.trim()) return;
    setBusy(true);
    try {
      const draft = await props.client.createDraft({ connectionId, threadId: props.context.threadId, to: parseAddresses(to), cc: parseAddresses(cc), subject: subject.trim(), body });
      if (!draft.draft_id || !Number.isInteger(draft.revision) || draft.revision < 1 || !/^[a-f0-9]{64}$/i.test(draft.content_sha256) || !/^[a-f0-9]{64}$/i.test(draft.recipient_digest ?? "") || !Array.isArray(draft.recipient_addresses) || !sameAddresses(draft.recipient_addresses, parseAddresses(to)) || !Array.isArray(draft.cc_addresses) || !sameAddresses(draft.cc_addresses, parseAddresses(cc)) || draft.subject !== subject.trim() || (draft.connection_id && draft.connection_id !== connectionId) || draft.bcc_addresses?.length) throw new Error("mailhub_draft_receipt_incomplete");
      setSaved(draft);
      setQueued(false);
    } catch (reason) { props.onError(reason); }
    finally { setBusy(false); }
  };
  const send = async () => {
    if (busy || !saved || !props.client.confirmDraftSend || queued || !/^[a-f0-9]{64}$/i.test(saved.content_sha256) || !/^[a-f0-9]{64}$/i.test(saved.recipient_digest ?? "")) return;
    setBusy(true);
    try {
      const approval = await props.client.confirmDraftSend(saved);
      if (!approval.confirmationRef?.trim()) throw new Error("mailhub_send_confirmation_missing");
      await props.client.sendDraft({ draftId: saved.draft_id, expectedRevision: saved.revision, contentSha256: saved.content_sha256, recipientDigest: saved.recipient_digest!, confirmationRef: approval.confirmationRef });
      setQueued(true);
    } catch (reason) { props.onError(reason); }
    finally { setBusy(false); }
  };
  const sendReady = Boolean(saved && props.client.confirmDraftSend && !queued && /^[a-f0-9]{64}$/i.test(saved.content_sha256) && /^[a-f0-9]{64}$/i.test(saved.recipient_digest ?? ""));
  return <section className="mailhub-workspace__composer" aria-label={text.draftEditorLabel}><div className="mailhub-workspace__composer-head"><Heading>{props.context.threadId ? text.replyDraft : text.newDraft}</Heading><button type="button" onClick={props.onClose} disabled={busy}>{text.closeDraft}</button></div><p>{text.draftNotice}</p><form onSubmit={(event) => { event.preventDefault(); void save(); }}><label>{text.draftAccount}<select value={connectionId} disabled={busy || Boolean(props.context.threadId)} required onChange={(event) => { setConnectionId(event.target.value); invalidate(); }}><option value="">{text.chooseAccount}</option>{props.connections.map((connection) => <option key={connection.connection_id} value={connection.connection_id}>{connection.email_address} · {connection.provider}</option>)}</select></label><label>{text.draftTo}<input value={to} disabled={busy} required onChange={(event) => { setTo(event.target.value); invalidate(); }} /></label><label>{text.draftCc}<input value={cc} disabled={busy} onChange={(event) => { setCc(event.target.value); invalidate(); }} /></label><label>{text.draftSubject}<input value={subject} disabled={busy} required onChange={(event) => { setSubject(event.target.value); invalidate(); }} /></label><label>{text.draftBody}<textarea value={body} disabled={busy} required onChange={(event) => { setBody(event.target.value); invalidate(); }} /></label><button type="submit" disabled={busy || !connectionId || !parseAddresses(to).length || !subject.trim() || !body.trim() || Boolean(saved)}>{text.saveDraft}</button></form>{saved ? <div className="mailhub-workspace__draft-review"><p role="status">{queued ? text.sendQueued : text.draftSaved}</p><dl><div><dt>{text.draftTo}</dt><dd>{saved.recipient_addresses.join(text.addressSeparator)}</dd></div><div><dt>{text.draftCc}</dt><dd>{saved.cc_addresses.join(text.addressSeparator) || text.notShown}</dd></div><div><dt>{text.draftSubject}</dt><dd>{saved.subject}</dd></div><div><dt>{text.draftRevision}</dt><dd>{saved.revision}</dd></div></dl>{!props.client.confirmDraftSend ? <p>{text.hostConfirmationRequired}</p> : null}<button type="button" disabled={busy || !sendReady} onClick={() => void send()}>{text.requestSend}</button></div> : null}</section>;
}

function Candidates(props: { text: MailHubMessages; cardHeading: HeadingTag; client: MailHubUiClient; candidates: MailHubUiCandidate[]; busy: boolean; onAction: (action: () => Promise<unknown>) => Promise<void> }) {
  const { text, cardHeading: Heading } = props;
  return <div className="mailhub-workspace__cards">{props.candidates.map((candidate) => <article className="mailhub-workspace__card" key={candidate.candidate_id}><span>{candidate.candidate_type} · v{candidate.revision}</span><Heading>{candidate.title ?? text.unnamedCandidate}</Heading><p>{candidate.summary ?? ""}</p><div className="mailhub-workspace__card-actions"><button type="button" disabled={props.busy} onClick={() => void props.onAction(() => props.client.reviewCandidate({ candidateId: candidate.candidate_id, approved: false, expectedRevision: candidate.revision, reviewReason: text.rejectReason }))}>{text.reject}</button><button type="button" disabled={props.busy} onClick={() => void props.onAction(() => props.client.reviewCandidate({ candidateId: candidate.candidate_id, approved: true, expectedRevision: candidate.revision }))}>{text.approve}</button></div></article>)}{!props.candidates.length ? <p>{text.emptyCandidates}</p> : null}</div>;
}

function Connections(props: { text: MailHubMessages; cardHeading: HeadingTag; client: MailHubUiClient; connections: MailHubUiConnection[]; busy: boolean; onAction: (action: () => Promise<unknown>) => Promise<void> }) {
  const { text, cardHeading: Heading } = props;
  return <div className="mailhub-workspace__cards">{props.connections.map((connection) => <article className="mailhub-workspace__card" key={connection.connection_id}><Heading>{connection.email_address}</Heading><p>{connection.provider} · {connection.content_mode ?? text.boundedProcessing}</p><p>{text.scopeLabel}{(connection.granted_scopes ?? []).join(" · ") || text.notShown}</p><dl className="mailhub-workspace__facts"><div><dt>{text.statusLabel}</dt><dd>{connection.status}</dd></div><div><dt>{text.syncHealthLabel}</dt><dd>{connection.sync_state ?? text.healthUnknown}</dd></div><div><dt>{text.lastSyncLabel}</dt><dd>{connection.last_sync_at ? formatDate(connection.last_sync_at, text.locale) : text.neverSynced}</dd></div></dl>{connection.error_code ? <p className="mailhub-workspace__warning" role="alert">{connection.error_code}{text.connectionWarningSuffix}</p> : null}<div className="mailhub-workspace__card-actions"><button type="button" disabled={props.busy} onClick={() => void props.onAction(() => props.client.enqueueSync(connection.connection_id))}>{text.syncNow}</button><span>{connection.status}</span></div></article>)}{!props.connections.length ? <p role="status">{text.emptyConnections}</p> : null}</div>;
}

function formatDate(value: string, locale: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString(locale);
}
