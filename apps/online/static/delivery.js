"use strict";

// Only a human action on the server's frozen preview can reach /send.
let allowSending = false;
let allowOcr = false;
let envelope = null;
let historyRevision = 0;
const deliveryLabels = {compose: "新邮件", reply: "回复", forward: "转发正文"};
const outcomes = {
  accepted: "发件服务器已接受，尚不能确认送达。",
  failed: "未发送成功，请检查收件地址及邮箱授权。",
  unknown: "发送中或结果未知，请先核对发送记录及邮箱，避免重复发送。"
};

function senders() {
  return allowSending ? connections.filter(box => box.sync && box.status === "active") : [];
}

function closeDelivery() {
  envelope = null;
  $("delivery-dialog").close();
  $("delivery-form").reset();
  $("delivery-form").inert = false;
  $("delivery-from").replaceChildren();
  for (const id of ["envelope","heading","text","expiry","status"]) $("delivery-" + id).textContent = "";
}

function closeHistory() {
  historyRevision++;
  $("outbox-dialog").close();
  $("outbox-rows").replaceChildren();
}

function resetDelivery() {
  allowSending = allowOcr = false;
  closeDelivery();
  closeHistory();
  $("outbox-open").hidden = $("message-write").hidden = $("consult-edit").hidden = $("compose-edit").hidden = true;
}

function configureDelivery(boxes) {
  if (boxes.can_send !== true) resetDelivery();
  allowOcr = boxes.can_ocr === true;
  allowSending = boxes.can_send === true;
  $("outbox-open").hidden = !allowSending;
  if (envelope && !senders().some(box => box.connection_id === $("delivery-from").value)) closeDelivery();
}

function editDelivery(action, item, body = "") {
  const available = senders().filter(box => !item || box.connection_id === item.connection_id);
  if (!available.length) return;
  closeDelivery();
  envelope = {action, message_id: item?.message_id || null};
  const from = $("delivery-from");
  for (const box of available) from.add(new Option(box.email_address, box.connection_id));
  if (available.some(box => box.connection_id === selected)) from.value = selected;
  from.disabled = !!item;
  $("delivery-to").readOnly = action === "reply";
  $("delivery-to").value = action === "reply" ? item.sender_address : "";
  const subject = action === "compose" && body.match(/^(?:主题|subject)\s*[:：]\s*([^\n]+)\n+/i);
  $("delivery-subject").value = item ? (action === "reply" ? "Re: " : "Fwd: ") + item.subject : subject ? subject[1] : "";
  $("delivery-body").value = subject ? body.slice(subject[0].length) : body;
  $("delivery-hint").textContent = action === "forward"
    ? "预览时会追加原邮件的纯文本正文，不含附件。请检查引用内容。"
    : "仅发送纯文本。请核对地址和内容，预览后再确认发送。";
  $("delivery-title").textContent = deliveryLabels[action];
  $("delivery-preview").hidden = true;
  $("delivery-form").hidden = false;
  $("delivery-close").disabled = $("delivery-prepare").disabled = false;
  $("delivery-dialog").showModal();
  $(action === "reply" ? "delivery-body" : "delivery-to").focus();
}

async function prepareDelivery(event) {
  event.preventDefault();
  const draft = envelope;
  if (!draft || draft.busy) return;
  const data = {action: draft.action, message_id: draft.message_id,
    connection_id: $("delivery-from").value, recipient: $("delivery-to").value.trim(),
    subject: $("delivery-subject").value.trim(), body: $("delivery-body").value};
  draft.busy = true;
  $("delivery-form").inert = true;
  $("delivery-status").textContent = "正在核对发件邮箱…";
  try {
    const preview = await api("mail/preview", data, session.session_key);
    if (draft !== envelope) return;
    draft.id = preview.preview_id;
    $("delivery-title").textContent = "请核对即将发送的邮件";
    $("delivery-envelope").textContent = "发件人　" + preview.sender + "\n收件人　" + preview.recipient;
    $("delivery-heading").textContent = preview.subject;
    $("delivery-text").textContent = preview.body;
    $("delivery-expiry").textContent = "预览有效至 " + new Date(preview.expires_at).toLocaleTimeString("zh-CN") + "。确认后将实际发送，无法撤回。";
    $("delivery-status").textContent = "";
    $("delivery-form").hidden = true;
    $("delivery-edit").disabled = $("delivery-send").disabled = false;
    $("delivery-preview").hidden = false;
    $("delivery-edit").focus();
  } catch (error) {
    if (draft !== envelope) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    $("delivery-status").textContent = reason(error);
  } finally {
    if (draft === envelope) draft.busy = $("delivery-form").inert = false;
  }
}

async function confirmDelivery() {
  const draft = envelope;
  if (!draft?.id || draft.busy) return;
  draft.busy = true;
  $("delivery-edit").disabled = $("delivery-send").disabled = $("delivery-close").disabled = true;
  $("delivery-status").textContent = "正在提交，请勿重复发送…";
  let result = outcomes.unknown;
  try {
    const receipt = await api("mail/send", {preview_id: draft.id, confirmed:true}, session.session_key);
    result = outcomes[receipt.status] || outcomes.unknown;
  } catch (error) {
    if (error.status >= 400 && error.status < 500) result = reason(error);
  }
  if (draft !== envelope) return;
  draft.id = null;
  draft.busy = $("delivery-close").disabled = false;
  $("delivery-preview").hidden = true;
  $("delivery-title").textContent = "发送结果";
  $("delivery-status").textContent = result;
  $("delivery-close").focus();
}

async function showHistory() {
  const request = ++historyRevision;
  $("outbox-dialog").showModal();
  const root = $("outbox-rows");
  root.textContent = "正在读取发送记录…";
  try {
    const result = await api("mail/outbox", undefined, session.session_key);
    if (request !== historyRevision) return;
    root.textContent = result.data.length ? "" : "暂无发送记录。";
    for (const row of result.data) {
      const sender = connections.find(box => box.connection_id === row.connection_id);
      const record = element("article");
      record.append(element("strong", deliveryLabels[row.action] + " · " + (sender?.email_address || "原邮箱")),
        element("p", new Date(row.created_at).toLocaleString("zh-CN") + "　" + (outcomes[row.status] || outcomes.unknown)));
      root.append(record);
    }
  } catch (error) {
    if (request !== historyRevision) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    root.textContent = reason(error);
  }
}

function addRecognition(file, message) {
  if (!allowOcr || !["application/pdf","image/png","image/jpeg"].includes(file.mime) || file.size > 8388608) return;
  const block = element("section", null, "recognition");
  const button = element("button","识别附件 " + file.index + " 的文字","outline");
  const status = element("p");
  status.setAttribute("role","status");
  block.append(element("p","点击后将此附件交给组织配置的 ParseCore 识别，不会自动交给模型。"),button,status);
  $("message-files").append(block);
  button.onclick = async () => {
    if (!allowOcr || openedMessage !== message) return;
    button.disabled = true;
    status.textContent = "正在识别…";
    try {
      const data = await api(message.path + "/attachments/" + file.index + "/ocr", {}, session.session_key);
      if (message !== openedMessage) return;
      status.textContent = ({extracted:"已识别",partial:"仅部分识别",truncated:"文字已截断",unreadable:"未识别到文字"})[data.status];
      if (data.text) block.append(element("div",data.text));
      button.hidden = true;
    } catch (error) {
      if (message !== openedMessage) return;
      if (error.status === 401 || error.code === "session_changed") return restore();
      status.textContent = reason(error);
      button.disabled = false;
    }
  };
}

function exportReminder(reminder) {
  const utc = time => new Date(time).toISOString().replace(/[-:]/g,"").replace(/\.\d{3}/,"");
  const title = reminder.title.replace(/([\\;,])/g,"\\$1").replace(/\r?\n/g,"\\n");
  const lines = ["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//MailHub//Reminder//ZH","BEGIN:VEVENT",
    "UID:" + reminder.id + "@mailhub.local","DTSTAMP:" + utc(Date.now()), "DTSTART:" + utc(reminder.due_at),
    "SUMMARY:" + title,"BEGIN:VALARM","ACTION:DISPLAY","DESCRIPTION:" + title,
    "TRIGGER:-PT24H","END:VALARM","END:VEVENT","END:VCALENDAR"];
  const encoder = new TextEncoder();
  const calendar = lines.map(line => {
    let length = 0, out = "";
    for (const char of line) {
      const bytes = encoder.encode(char).length;
      if (length + bytes > 75) { out += "\r\n "; length = 1; }
      length += bytes;
      out += char;
    }
    return out;
  }).join("\r\n") + "\r\n";
  const link = element("a");
  link.href = URL.createObjectURL(new Blob([calendar],{type:"text/calendar;charset=utf-8"}));
  link.download = "mailhub-reminder.ics";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href),30000);
}

window.addEventListener("DOMContentLoaded", () => {
  $("compose-edit").onclick = () => editDelivery("compose", null, $("compose-result").textContent);
  $("message-reply").onclick = () => editDelivery("reply", openedMessage.item);
  $("message-forward").onclick = () => editDelivery("forward", openedMessage.item);
  $("delivery-close").onclick = closeDelivery;
  $("delivery-dialog").oncancel = event => {
    if ($("delivery-close").disabled) event.preventDefault();
    else closeDelivery();
  };
  $("delivery-form").onsubmit = prepareDelivery;
  $("delivery-edit").onclick = () => {
    envelope.id = null;
    $("delivery-title").textContent = deliveryLabels[envelope.action];
    $("delivery-preview").hidden = true;
    $("delivery-form").hidden = false;
  };
  $("delivery-send").onclick = confirmDelivery;
  $("outbox-open").onclick = showHistory;
  $("outbox-close").onclick = $("outbox-dialog").oncancel = closeHistory;
});
