import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { PaperclipIcon } from "@phosphor-icons/react/dist/csr/Paperclip";
import { XIcon } from "@phosphor-icons/react/dist/csr/X";
import type { OutboxAttachment, OutboxAttachmentInput, OutboxRecord, ResumeScreeningClient, ResumeScreeningFullMessage, WorkspaceRequest } from "./resume-screening.js";
import { MessageDownload } from "./hosted-account.js";
import "./outbox-panel.css";

type OutboxClient = Pick<ResumeScreeningClient, "getOutbox" | "updateOutbox" | "sendOutbox" | "workspace">;
type DraftFile = OutboxAttachment & { file?: File };
const MIB = 1024 * 1024;
const MAX_FILES = 10;
const MAX_FILE_BYTES = 10 * MIB;
const MAX_TOTAL_BYTES = 16 * MIB;
export type OutboxGuard = "dirty" | "working" | "uncertain" | null;

function workBuddyLabel(record: OutboxRecord) {
  if (record.status !== "draft" || !("workbuddy_request" in record)) return null;
  if (record.workbuddy_request === "request_send") return "WorkBuddy 申请发送";
  return record.workbuddy_request === "draft" ? "WorkBuddy 草稿" : null;
}

export function OutboxPanel(props: {
  records: OutboxRecord[];
  record: OutboxRecord | null;
  loading: boolean;
  error: string;
  workspaceBusy?: boolean;
  onGuardChange?: (guard: OutboxGuard) => void;
  client: OutboxClient;
  onSelect: (id: string) => void;
  onRecordChange: (record: OutboxRecord) => void;
  onRefreshList: () => Promise<void>;
  onOpenMessage: (jobId: string, resultId: string) => void;
  onUnauthorized: () => void;
}) {
  const { record } = props;
  const [toText, setToText] = useState("");
  const [ccText, setCcText] = useState("");
  const [bccText, setBccText] = useState("");
  const [files, setFiles] = useState<DraftFile[]>([]);
  const [review, setReview] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [subject, setSubject] = useState("");
  const [bodyText, setBodyText] = useState("");
  const [working, setWorking] = useState<"save" | "send" | "refresh" | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const filePicker = useRef<HTMLInputElement>(null);
  const previous = useRef<OutboxRecord | null>(null);
  const dirty = useRef(false);

  const savedRecipients = record?.to.join(", ") ?? "";
  const savedCc = record?.cc?.join(", ") ?? "";
  const savedBcc = record?.bcc?.join(", ") ?? "";
  // Hydrate the editor before input is possible. A list refresh can recreate the
  // recipients array without changing the draft, and must not reset local edits.
  const restoreFields = (next: OutboxRecord | null) => {
    setToText(next?.to.join(", ") ?? "");
    setCcText(next?.cc?.join(", ") ?? "");
    setBccText(next?.bcc?.join(", ") ?? "");
    setSubject(next?.subject ?? "");
    setBodyText(next?.body_text ?? "");
    setFiles(next?.attachments ?? []);
    setConflict(false);
    dirty.current = false;
    previous.current = next;
  };
  useLayoutEffect(() => {
    const idChanged = previous.current?.id !== record?.id;
    if (!idChanged && dirty.current && previous.current?.revision !== record?.revision) {
      setConflict(true);
      setReview(null);
      return;
    }
    restoreFields(record);
    if (idChanged) {
      setReview(null);
      setNotice("");
      setError("");
      setUncertain(false);
    }
  }, [record?.id, record?.revision, savedRecipients, savedCc, savedBcc, record?.subject, record?.body_text]);

  const recipients = useMemo(() => parseRecipients(toText), [toText]);
  const cc = useMemo(() => parseRecipients(ccText), [ccText]);
  const bcc = useMemo(() => parseRecipients(bccText), [bccText]);
  const ccChanged = cc.join(", ") !== savedCc;
  const bccChanged = bcc.join(", ") !== savedBcc;
  const addressesChanged = recipients.join(", ") !== savedRecipients || ccChanged || bccChanged;
  const filesChanged = files.length !== (record?.attachments?.length ?? 0) || files.some((file, index) => file.id !== record?.attachments?.[index]?.id);
  const changed = Boolean(record && (conflict || filesChanged || addressesChanged || subject !== record.subject || bodyText !== record.body_text));
  useLayoutEffect(() => { dirty.current = changed; }, [changed]);
  const locked = working !== null || props.workspaceBusy;
  const guard: OutboxGuard = working ? "working" : changed ? "dirty" : uncertain ? "uncertain" : null;
  const { onGuardChange } = props;
  useLayoutEffect(() => {
    onGuardChange?.(guard);
    return () => onGuardChange?.(null);
  }, [guard, onGuardChange]);
  const reviewing = record && review === reviewKey(record) && !changed;
  const displayStatus: OutboxRecord["status"] = record?.status === "draft" && uncertain ? "unknown" : record?.status ?? "draft";
  const historyVisible = historyOpen || (!record && props.records.length > 0);

  useEffect(() => {
    if (!record || record.status !== "sending") return undefined;
    let alive = true;
    let inFlight = false;
    const poll = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const next = await props.client.getOutbox(record.id);
        if (!alive) return;
        props.onRecordChange(next);
        setUncertain(false);
        setError("");
        if (next.status !== "sending") {
          setNotice(statusMessage(next.status));
          await props.onRefreshList();
        }
      } catch (cause) {
        if (!alive) return;
        if (isUnauthorized(cause)) props.onUnauthorized();
        setError("暂时无法更新发送进度；页面保留最近一次已确认的状态。可稍后刷新邮件记录。" );
      } finally {
        inFlight = false;
      }
    };
    const timer = window.setInterval(() => void poll(), 1_500);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [props.client, props.onRecordChange, props.onRefreshList, props.onUnauthorized, record?.id, record?.status]);

  const refresh = async (discard = false) => {
    if (!record || locked || (changed && !discard)) return;
    setWorking("refresh");
    setError("");
    try {
      const next = await props.client.getOutbox(record.id);
      if (next.id !== record.id) throw new Error("outbox_record_changed");
      restoreFields(next);
      setReview(null);
      props.onRecordChange(next);
      setUncertain(false);
      setNotice(statusMessage(next.status));
      await props.onRefreshList();
    } catch (cause) {
      if (isUnauthorized(cause)) props.onUnauthorized();
      setError("无法读取这封邮件的最新状态。页面保留最近一次已确认的信息，请稍后重试。" );
    } finally {
      setWorking(null);
    }
  };

  const save = async (): Promise<OutboxRecord | null> => {
    if (!record || locked || conflict || record.status !== "draft" || !changed) return null;
    setWorking("save");
    setError("");
    setNotice("");
    try {
      const attachments = filesChanged ? await Promise.all(files.map(fileInput)) : undefined;
      const next = await props.client.updateOutbox(record.id, {
        revision: record.revision,
        to: recipients,
        ...(ccChanged ? { cc } : {}),
        ...(bccChanged ? { bcc } : {}),
        ...(attachments ? { attachments } : {}),
        subject,
        body_text: bodyText,
      });
      if (next.id !== record.id || next.revision !== record.revision + 1 || next.status !== "draft" ||
          files.length !== (next.attachments?.length ?? 0) || files.some((file, index) => {
            const stored = next.attachments?.[index];
            return !stored || file.name !== stored.name || file.size !== stored.size || (!file.file && file.id !== stored.id);
          })) throw Object.assign(new Error(), { code: "mail_outbox_revision_conflict" });
      restoreFields(next);
      props.onRecordChange(next);
      setNotice(`草稿已保存 · 第 ${next.revision} 版`);
      await props.onRefreshList().catch(() => setError("草稿已保存，邮件记录列表暂时未能刷新。"));
      return next;
    } catch (cause) {
      if (isUnauthorized(cause)) props.onUnauthorized();
      if (isConflict(cause)) setConflict(true);
      setError(outboxErrorMessage(cause, "草稿未能保存。当前编辑内容仍保留。"));
      return null;
    } finally {
      setWorking(null);
    }
  };

  const saveDraft = async () => { await save(); };

  const addFiles = (selected: File[]) => {
    if (locked || conflict || !selected.length) return;
    const total = files.reduce((sum, item) => sum + item.size, 0) + selected.reduce((sum, item) => sum + item.size, 0);
    const large = selected.find(item => item.size > MAX_FILE_BYTES);
    setReview(null);
    setNotice("");
    if (files.length + selected.length > MAX_FILES) return setError("最多添加 10 个附件。本次选择未加入草稿。");
    if (large) return setError(`“${large.name}”超过 10 MiB。本次选择未加入草稿。`);
    if (total > MAX_TOTAL_BYTES) return setError("附件合计不能超过 16 MiB。本次选择未加入草稿。");
    setError("");
    setFiles([...files, ...selected.map(file => ({ id: crypto.randomUUID(), file, name: file.name, size: file.size }))]);
  };

  const copyOnly = record?.status === "sent" && record.items.some((item) => item.sent_copy_status !== "saved");
  const send = async () => {
    if (!record || locked || conflict || record.status === "unknown" || (record.status === "sent" && !copyOnly) || record.status === "sending" || uncertain) return;
    setError("");
    setNotice("");
    let current = record;
    if (current.status === "draft" && !recipients.length) {
      setError("请至少填写一个收件人。");
      return;
    }
    if (current.status === "draft" && changed) {
      const saved = await save();
      if (!saved) return;
      current = saved;
    }
    if (!copyOnly && !reviewing && (changed || current.requires_review || current.attachments?.length || current.cc?.length || current.bcc?.length || current.kind !== "compose")) {
      setReview(reviewKey(current));
      return;
    }
    setReview(null);
    setWorking("send");
    try {
      const next = await props.client.sendOutbox(current.id, { revision: current.revision });
      props.onRecordChange(next);
      setUncertain(false);
      setNotice(copyOnly ? (next.items.every(item => item.sent_copy_status === "saved") ? "已确认发件副本。" : "已请求核对发件副本，未重新投递。") : next.status === "sending" ? "发送请求已提交，正在查询发送进度。" : statusMessage(next.status));
      await props.onRefreshList();
    } catch (cause) {
      if (isUnauthorized(cause)) props.onUnauthorized();
      if (isDefiniteRequestRejection(cause)) {
        if (isConflict(cause)) setConflict(true);
        setError(outboxErrorMessage(cause, "发送请求未能提交。请刷新状态后重试。"));
        return;
      }
      // A failed response may mean the server accepted the request but its reply was lost.
      // Read back the record before deciding whether a retry is safe.
      try {
        const latest = await props.client.getOutbox(current.id);
        props.onRecordChange(latest);
        setUncertain(latest.status === "unknown");
        setNotice(latest.status === "unknown" ? "发送结果待核对。为避免重复发送，请先核对邮箱。" : outboxErrorMessage(cause, "发送请求未成功，请核对当前邮件状态后重试。"));
        await props.onRefreshList();
      } catch (readError) {
        if (isUnauthorized(readError)) props.onUnauthorized();
        setUncertain(true);
        setError(outboxErrorMessage(readError, "未能确认发送结果。为避免重复发送，请刷新状态并核对邮箱后再操作。"));
      }
    } finally {
      setWorking(null);
    }
  };

  const reviewPanel = reviewing && record ? (
    <section className="outbox-panel__review" aria-label="发送前核对">
      <strong role="status">发送前核对 · 第 {record.revision} 版</strong>
      <p>发件人　{record.sender}</p>
      <RecipientSummary record={record} />
      {record.kind === "forward" ? <p>每封转发邮件包含一份原始邮件（.eml）及其附件。</p> :
        record.attachments?.length ? <FileListView files={record.attachments} /> : <p>无外发附件</p>}
      {record.bcc?.length ? <p>密送地址不会显示在收件人收到的邮件头中。</p> : null}
    </section>
  ) : null;

  return (
    <section className={"resume-screening__panel outbox-panel" + (historyVisible ? " has-history" : "")} aria-labelledby="outbox-panel-heading">
      <div className="outbox-panel__header">
        <div>
          <h2 id="outbox-panel-heading">邮件工作台</h2>
        </div>
        <div className="outbox-panel__header-actions">
        <button type="button" className="resume-screening__button resume-screening__button--secondary" aria-expanded={historyVisible} aria-controls="outbox-history" onClick={() => setHistoryOpen(!historyOpen)}>邮件记录</button>
        <button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={() => record ? void refresh() : void props.onRefreshList()} disabled={locked || changed || props.loading}>
          {working === "refresh" || props.loading ? "正在刷新…" : "刷新状态"}
        </button>
        </div>
      </div>

      {props.loading ? <p className="outbox-panel__muted" role="status">正在读取邮件记录…</p> : null}
      {props.error ? <div className="outbox-panel__error" role="alert">{props.error}</div> : null}

      <div className="outbox-panel__layout">
        {historyVisible ? <nav className="outbox-panel__history" id="outbox-history" aria-label="邮件记录历史">
          <h3>邮件记录 <span>{props.records.length}</span></h3>
          {!props.loading && !props.error && !props.records.length ? <p className="outbox-panel__muted">还没有邮件记录。可以在左侧对话中起草或转发邮件。</p> : null}
          <ul>
            {props.records.map((item) => (
              <li key={item.id}>
                <button type="button" className={"outbox-panel__history-item" + (record?.id === item.id ? " is-selected" : "")} aria-current={record?.id === item.id ? "true" : undefined} disabled={locked || changed} onClick={() => { props.onSelect(item.id); setHistoryOpen(false); }}>
                  <span className="outbox-panel__history-subject">{recordTitle(item)}</span>
                  {workBuddyLabel(item) && <small>{workBuddyLabel(item)}</small>}
                  <span className={"outbox-panel__status outbox-panel__status--" + (record?.id === item.id && uncertain && item.status === "draft" ? "unknown" : item.status)}>{statusLabel(record?.id === item.id && uncertain && item.status === "draft" ? "unknown" : item.status)}</span>
                  <time dateTime={item.updated_at}>{formatDate(item.updated_at)}</time>
                </button>
              </li>
            ))}
          </ul>
        </nav> : null}

        <div className="outbox-panel__detail">
          {!record ? (
            <div className="outbox-panel__empty">
              <span aria-hidden="true">✉</span>
              <h3>{props.loading ? "正在读取邮件记录" : "选择一封邮件"}</h3>
              <p>{props.loading ? "邮件状态加载完成后会显示在这里。" : props.records.length ? "选择左侧记录查看内容和发送进度。" : "在左侧对话中说明收件人和邮件内容，即可开始起草。草稿不会自动发送。"}</p>
            </div>
          ) : (
            <>
              <div className="outbox-panel__detail-heading">
                <div>
                  <div className="outbox-panel__title-row">
                    <h3>{recordTitle(record)}</h3>
                    <span className={"outbox-panel__status outbox-panel__status--" + displayStatus}>{statusLabel(displayStatus)}</span>
                  </div>
                  <p>{workBuddyLabel(record) ?? (record.kind === "forward" ? "转发邮件" : record.kind === "reply" ? "回复邮件" : "撰写邮件")} · 更新于 {formatDate(record.updated_at)}</p>
                </div>
                {record.status === "sent" && record.items.length === 1 && record.items[0].status === "sent" ? <MessageDownload className="resume-screening__button resume-screening__button--secondary" href={rawUrl(record.id, record.items[0].id)} download="mailhub-sent-message.eml">下载已发邮件 (.eml)</MessageDownload> : null}
              </div>
              {record.sender ? <p className="outbox-panel__sender">发件人：{record.sender}</p> : null}
              {record.has_source && props.client.workspace ? (
                <OriginalPreview key={record.id} id={record.id} request={props.client.workspace} onUnauthorized={props.onUnauthorized} />
              ) : null}

              {record.status === "draft" ? (
                <form className="outbox-panel__editor" onChange={() => { setReview(null); setNotice(""); }} onSubmit={(event) => { event.preventDefault(); void saveDraft(); }}>
                  {record.kind === "reply" ? <p className="outbox-panel__muted">回复不附带原邮件和附件。请核对收件人并补充正文，点击“发送邮件”后才会发送。</p> : null}
                  {record.kind === "forward" ? <p className="outbox-panel__muted">转发会包含原邮件（.eml）及其附件。请核对收件人和转发内容，点击“发送邮件”后才会发送。</p> : null}
                  <label htmlFor="outbox-recipients">收件人 <span>多个地址用逗号分隔，三栏合计最多 10 人</span></label>
                  <input id="outbox-recipients" type="text" autoComplete="email" value={toText} onChange={(event) => setToText(event.target.value)} disabled={locked} />
                  <div className="outbox-panel__copies">
                    <div>
                      <label htmlFor="outbox-cc">抄送</label>
                      <input id="outbox-cc" type="text" autoComplete="off" value={ccText} onChange={(event) => setCcText(event.target.value)} disabled={locked} />
                    </div>
                    <div>
                      <label htmlFor="outbox-bcc">密送</label>
                      <input id="outbox-bcc" type="text" autoComplete="off" value={bccText} onChange={(event) => setBccText(event.target.value)} disabled={locked} />
                    </div>
                  </div>
                  <label htmlFor="outbox-subject">主题</label>
                  <input id="outbox-subject" type="text" value={subject} onChange={(event) => setSubject(event.target.value)} disabled={locked} />
                  <label htmlFor="outbox-body">正文</label>
                  <textarea id="outbox-body" rows={10} value={bodyText} onChange={(event) => setBodyText(event.target.value)} disabled={locked} />
                  {record.kind !== "forward" && (
                    <section className="outbox-panel__attachments" aria-label="外发附件">
                      <div className="outbox-panel__attachment-actions">
                        <input hidden ref={filePicker} type="file" multiple aria-label="选择本地附件" disabled={locked || conflict}
                          onChange={event => { addFiles(Array.from(event.target.files ?? [])); event.target.value = ""; }} />
                        <button type="button" className="resume-screening__button resume-screening__button--secondary"
                          disabled={locked || conflict || files.length >= MAX_FILES} onClick={() => filePicker.current?.click()}>
                          <PaperclipIcon size={19} aria-hidden="true" />添加附件
                        </button>
                        <span>最多 10 个，单个 10 MiB，合计 16 MiB</span>
                      </div>
                      {!!files.length && <FileListView files={files} disabled={locked || conflict} remove={id => {
                        setFiles(files.filter(item => item.id !== id)); setReview(null); setNotice(""); setError("");
                      }} />}
                    </section>
                  )}
                  {uncertain ? <p className="outbox-panel__warning" role="alert">发送结果尚不明确。为避免重复发送，请先核对邮箱中的发件记录；刷新确认状态前不能再次发送。</p> : null}
                  <div className="outbox-panel__commit">
                  {reviewPanel}
                  <div className="outbox-panel__actions">
                    <span className="outbox-panel__version" role="status">{conflict ? "版本冲突" : changed ? "修改未保存" : `已保存 · 第 ${record.revision} 版`}</span>
                    {changed && !locked && !conflict && <button type="button" className="resume-screening__button resume-screening__button--quiet"
                      onClick={() => { restoreFields(record); setReview(null); setError(""); setNotice("已放弃未保存的修改。"); }}>放弃修改</button>}
                    {reviewing ? <button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={() => setReview(null)}>继续编辑</button> :
                      <button type="submit" className="resume-screening__button resume-screening__button--secondary" disabled={!changed || locked || conflict || uncertain}>{working === "save" ? "正在保存…" : "保存草稿"}</button>}
                    <button type="button" className="resume-screening__button resume-screening__button--primary" onClick={() => void send()} disabled={locked || !recipients.length || uncertain || conflict}>{working === "send" ? "正在提交…" : reviewing ? "确认发送" : "发送邮件"}</button>
                  </div>
                  </div>
                </form>
              ) : (
                <>
                  <RecipientSummary record={record} />
                  {!!record.attachments?.length && <FileListView files={record.attachments} />}
                  {record.status === "sending" ? <p className="outbox-panel__progress" role="status"><span className="resume-screening__spinner" aria-hidden="true" />正在查询服务器发送状态…</p> : null}
                  {record.status === "unknown" || uncertain ? <p className="outbox-panel__warning" role="alert">发送结果尚不明确。为避免重复发送，请先核对邮箱中的发件记录；确认状态前不能再次发送。</p> : null}
                  {record.status === "partial" ? <p className="outbox-panel__warning">部分邮件未能发送。重试时只会处理后端确认尚未成功的邮件。</p> : null}
                  {record.error_code && (record.status === "failed" || record.status === "partial") ? <p className="outbox-panel__warning">发送过程中遇到问题。请查看下方逐封状态，必要时重试未成功邮件。</p> : null}
                  {record.body_text || record.kind !== "forward" ? <pre className="outbox-panel__body">{record.body_text || "（正文为空）"}</pre> : null}
                  {record.status === "failed" || record.status === "partial" ? <>
                    {reviewPanel}
                    <div className="outbox-panel__actions">
                      {reviewing ? <button type="button" className="resume-screening__button resume-screening__button--secondary" onClick={() => setReview(null)}>取消</button> : null}
                      <button type="button" className="resume-screening__button resume-screening__button--primary" onClick={() => void send()} disabled={locked || uncertain}>{working === "send" ? "正在提交…" : reviewing ? "确认发送" : record.status === "partial" ? "重试未完成的邮件" : "重试发送"}</button>
                    </div>
                  </> : null}
                </>
              )}

              {conflict && <div className="outbox-panel__warning">
                <p>当前内容尚未覆盖新版。请先复制需要保留的修改，载入后需重新选择未保存的附件。</p>
                <button type="button" className="resume-screening__button resume-screening__button--secondary"
                  disabled={locked} onClick={() => void refresh(true)}>放弃修改并载入最新版本</button>
              </div>}
              {error ? <p className="outbox-panel__error" role="alert">{error}</p> : null}
              {notice ? <p className="outbox-panel__notice" role="status">{notice}</p> : null}

              {record.items.length ? (
                <section className="outbox-panel__items" aria-labelledby="outbox-items-heading">
                  <h4 id="outbox-items-heading">逐封发送状态 <span>{record.items.length}</span></h4>
                  <ul>
                    {record.items.map((item) => (
                      <li key={item.id}>
                        <div className="outbox-panel__item-copy">
                          <strong>{item.subject || "（无主题）"}</strong>
                          <span className={"outbox-panel__status outbox-panel__status--" + item.status}>{record.status === "draft" ? "尚未发送" : itemStatusLabel(item.status)}</span>
                          {record.status !== "draft" ? <small>已发副本：{copyStatusLabel(item.sent_copy_status)}</small> : null}
                        </div>
                        {record.source_job_id && item.source_result_id ? <button type="button" className="resume-screening__link-button" disabled={locked || changed} onClick={() => props.onOpenMessage(record.source_job_id!, item.source_result_id!)}>查看原邮件</button> : null}
                        {item.status === "sent" ? <MessageDownload href={rawUrl(record.id, item.id)} download="mailhub-sent-message.eml">下载此封 (.eml)</MessageDownload> : null}
                      </li>
                    ))}
                  </ul>
                </section>
              ) : null}
              {copyOnly && <div className="outbox-panel__warning">
                <p>邮件已由服务器接收。可核对已发目录并补存缺失的副本，不会重新投递。写入结果不明的副本只查询。</p>
                <button type="button" className="resume-screening__button" onClick={() => void send()} disabled={locked || uncertain}>{working === "send" ? "正在核对…" : "核对并补存副本"}</button>
              </div>}
            </>
          )}
        </div>
      </div>
    </section>
  );
}

function reviewKey(record: OutboxRecord) {
  return JSON.stringify([record.id, record.revision, record.sender, record.to, record.cc, record.bcc,
    record.subject, record.body_text, record.attachments, record.items.map(item => item.id)]);
}

function isConflict(error: unknown) {
  return !!error && typeof error === "object" && "code" in error && error.code === "mail_outbox_revision_conflict";
}

function fileInput(item: DraftFile): Promise<OutboxAttachmentInput> {
  if (!item.file) return Promise.resolve({ id: item.id });
  const file = item.file;
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = reader.onabort = () => reject(Object.assign(new Error(), { code: "attachment_read_failed" }));
    reader.onload = () => resolve({ name: item.name, data_base64: String(reader.result).split(",")[1] });
    reader.readAsDataURL(file);
  });
}

function fileSize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < MIB) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / MIB).toFixed(1)} MiB`;
}

function FileListView({ files, remove, disabled }: { files: OutboxAttachment[]; remove?: (id: string) => void; disabled?: boolean }) {
  return <div className="outbox-panel__files">
    <strong>附件 {files.length} 个 · {fileSize(files.reduce((sum, file) => sum + file.size, 0))}</strong>
    <ul>{files.map(item => <li key={item.id}>
      <bdi>{item.name}</bdi><span>{fileSize(item.size)}</span>
      {remove && <button type="button" className="resume-screening__link-button" disabled={disabled} aria-label={`移除附件 ${item.name}`} onClick={() => remove(item.id)}><XIcon size={17} aria-hidden="true" />移除</button>}
    </li>)}</ul>
  </div>;
}

function RecipientSummary({ record }: { record: OutboxRecord }) {
  return (
    <dl className="outbox-panel__meta">
      <div><dt>收件人</dt><dd>{record.to.length ? record.to.join("、") : "尚未填写"}</dd></div>
      {record.cc?.length ? <div><dt>抄送</dt><dd>{record.cc.join("、")}</dd></div> : null}
      {record.bcc?.length ? <div><dt>密送</dt><dd>{record.bcc.join("、")}</dd></div> : null}
      {record.items.length <= 1 ? <div><dt>主题</dt><dd>{record.subject || "（无主题）"}</dd></div> : null}
    </dl>
  );
}

export function SavedDraftPreview({ record }: { record: OutboxRecord }) {
  return <section aria-label="草稿预览">
    <RecipientSummary record={record} />
    {!!record.attachments?.length && <FileListView files={record.attachments} />}
    <pre className="outbox-panel__body">{record.body_text || "（正文为空）"}</pre>
  </section>;
}

function OriginalPreview({ id, request, onUnauthorized }: { id: string; request: WorkspaceRequest; onUnauthorized: () => void }) {
  const [open, setOpen] = useState(false);
  const [message, setMessage] = useState<ResumeScreeningFullMessage | null>(null);
  const [error, setError] = useState("");

  const toggle = async () => {
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    setMessage(null);
    setError("");
    try {
      setMessage(await request<ResumeScreeningFullMessage>(`/outbox/${encodeURIComponent(id)}/source`));
    } catch (cause) {
      if (isUnauthorized(cause)) onUnauthorized();
      setError(outboxErrorMessage(cause, "暂时无法读取原邮件。请核对邮箱连接后重试。"));
    }
  };

  return (
    <section className="outbox-panel__source" aria-label="原邮件与附件">
      <button type="button" className="resume-screening__link-button" aria-expanded={open} disabled={open && !message && !error} onClick={() => void toggle()}>
        {open ? "收起原邮件" : "查看原邮件与附件"}
      </button>
      {open && (error ? <p role="alert" className="outbox-panel__error">{error}</p> : !message ?
        <p role="status" className="outbox-panel__muted">正在读取原邮件…</p> :
        <div className="outbox-panel__original">
          <strong>{message.subject || "（无主题）"}</strong>
          <dl className="outbox-panel__meta">
            <div><dt>发件人</dt><dd>{message.sender || "未知"}</dd></div>
            <div><dt>收件人</dt><dd>{(Array.isArray(message.to) ? message.to.join("、") : message.to) || "未显示"}</dd></div>
            {message.date && <div><dt>时间</dt><dd>{message.date}</dd></div>}
          </dl>
          <strong>原件附件（{message.attachments.length}）</strong>
          {message.attachments.length > 0 && <ul>
            {message.attachments.map((attachment, index) => (
              <li key={index}>{attachment.name || "未命名附件"} <span className="outbox-panel__muted">{attachment.mime}</span></li>
            ))}
          </ul>}
          {message.truncated || message.issues.length ? <p className="outbox-panel__warning">部分原件内容可能未完整显示，请在邮箱中核对。</p> : null}
          <pre className="outbox-panel__body">{message.body_text || "（无可显示的纯文本正文）"}</pre>
        </div>
      )}
    </section>
  );
}

function parseRecipients(value: string): string[] {
  return value.split(/[\n,;，；、]+/).map((address) => address.trim()).filter(Boolean);
}

function recordTitle(record: OutboxRecord): string {
  return record.kind === "forward" && record.items.length > 1
    ? `${record.items.length} 封邮件转发`
    : record.subject.trim() || "（无主题）";
}

function rawUrl(outboxId: string, itemId: string | undefined): string {
  return `/api/workspace/outbox/${encodeURIComponent(outboxId)}/messages/${encodeURIComponent(itemId ?? "")}/raw`;
}

function formatDate(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "时间未知";
  return new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(date);
}

function statusLabel(status: OutboxRecord["status"]): string {
  return ({ draft: "草稿", sending: "发送中", sent: "已发送（服务器已接收）", partial: "部分未发送", failed: "发送失败", unknown: "待核对" })[status];
}

function statusMessage(status: OutboxRecord["status"]): string {
  if (status === "sent") return "已发送（服务器已接收）。";
  if (status === "unknown") return "发送结果待核对。请先核对邮箱中的发件记录。";
  if (status === "partial") return "部分邮件未能发送，请查看逐封状态。";
  if (status === "failed") return "邮件发送失败。可核对错误状态后重试。";
  if (status === "sending") return "正在查询服务器发送状态。";
  return "这封邮件仍是草稿。";
}

function itemStatusLabel(status: OutboxRecord["items"][number]["status"]): string {
  return ({ pending: "等待发送", sending: "发送中", sent: "已发送（服务器已接收）", failed: "未发送", unknown: "待核对" })[status];
}

function copyStatusLabel(status: OutboxRecord["items"][number]["sent_copy_status"]): string {
  return ({ pending: "处理中", saved: "已保存", failed: "保存失败", unknown: "未确认" })[status];
}

function isUnauthorized(error: unknown): boolean {
  return Boolean(error && typeof error === "object" && "status" in error && error.status === 401);
}

function isDefiniteRequestRejection(error: unknown): boolean {
  return Boolean(error && typeof error === "object" && "status" in error && typeof error.status === "number" && error.status >= 400 && error.status < 500);
}

function outboxErrorMessage(error: unknown, fallback: string): string {
  const code = error && typeof error === "object" && "code" in error && typeof error.code === "string" ? error.code : "";
  if (code === "mail_execute_required") return "当前平台账号没有发信权限，请联系组织管理员。";
  if (code === "mail_outbox_revision_conflict") return "这封草稿已被其他操作更新。请刷新最新版本后再保存或发送；当前编辑内容仍保留。";
  if (code === "mail_outbox_not_editable") return "这封邮件已不能作为草稿修改。请刷新状态后核对邮件记录。";
  if (code === "mail_outbox_not_sendable") return "这封邮件当前不能发送。请刷新状态后核对邮件记录。";
  if (code === "mail_outbox_account_changed" || code === "screening_account_changed") return "邮箱连接已更改。请确认当前邮箱后重新读取邮件记录。";
  if (code === "mail_outbox_recipient_required") return "请至少填写一个收件人。";
  if (code === "mail_outbox_recipient_invalid") return "收件人地址格式无效，请检查后重试。";
  if (code === "mail_outbox_recipient_count_invalid" || code === "mail_outbox_recipient_duplicate") return "收件人列表无效或包含重复地址，请检查后重试。";
  if (code === "mail_outbox_subject_required" || code === "mail_outbox_subject_invalid") return "邮件主题无效，请检查后重试。";
  if (code === "mail_outbox_body_invalid") return "邮件正文无效，请检查内容后重试。";
  if (code === "attachment_read_failed") return "无法读取本地文件，请重新选择附件后保存。";
  if (code === "mail_outbox_attachment_invalid") return "附件名称、内容或引用无效，请移除后重新选择。";
  if (code === "mail_outbox_attachment_count_invalid") return "最多添加 10 个附件。";
  if (code === "mail_outbox_attachment_too_large") return "单个附件不能超过 10 MiB。";
  if (code === "mail_outbox_attachment_total_too_large") return "附件合计不能超过 16 MiB。";
  if (code === "mail_outbox_message_too_large") return "邮件内容及附件过大，请减少附件或分开发送。";
  if (code === "mail_outbox_source_required" || code === "mail_outbox_source_invalid") return "原邮件已无法读取。请从筛选结果中重新打开邮件并再次转发。";
  if (code === "mailbox_not_connected") return "邮箱连接不可用。请在设置中重新连接邮箱后重试。";
  if (code === "outbox_busy") return "邮件正在发送，暂时不能更改邮箱连接。请等待发送结束后重试。";
  return fallback;
}
