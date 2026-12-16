"use strict";

const $ = id => document.getElementById(id);
const channel = "BroadcastChannel" in window ? new BroadcastChannel("mailhub-account") : null;
let session = null;
let revision = 0;
let inviting = false;
let inspectedInvite = "";
let connections = [];
let messages = [];
let selected = "";
let canSummarize = false;
let digestRevision = 0;
let canBind = false;
let mailboxBusy = false;
let mailRevision = 0;
let mailPage = 1;
let mailTotal = 0;
let searchTimer;
let locateMessage = "";
let openedMessage = null;
let composeRevision = 0;
let offlineRevision = 0;
let offlineBusy = false;
let refreshTimer;
let assistantRevision = 0;
let assistant = null;
let assistantBusy = false;
let activeProject = null;
let sharePreview = null;
let shareRevision = 0;
let sharing = false;
let sharedLoaded = false;
let expiryTimer;
let reminderTimer;
const compact = matchMedia("(max-width: 900px)");

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function icon(id, className) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#" + id);
  svg.append(use);
  svg.setAttribute("aria-hidden", "true");
  if (className) svg.setAttribute("class", className);
  return svg;
}

async function api(path, payload, key, original = false) {
  const headers = { Accept: original ? "message/rfc822" : "application/json" };
  if (key) headers["X-MailHub-Session"] = key;
  if (payload) {
    headers["X-MailHub-Client"] = "workspace";
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch("/v1/" + path, {
    method: payload ? "POST" : "GET", headers, body: JSON.stringify(payload),
    credentials: "same-origin", mode: "same-origin", redirect: "error", cache: "no-store",
    signal: AbortSignal.timeout(!payload && path.startsWith("mail/messages/") ? 55000 :
      payload && (path.startsWith("mail/") || path.startsWith("assistant")) ? 150000 : 30000),
  });
  if (response.status === 204) return;
  if (original && response.ok) return response.blob();
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    throw Object.assign(new Error("request failed"), { status: response.status, code: data?.detail });
  }
  if (!data) throw new Error("invalid response");
  return data;
}

function reason(error) {
  switch (error.code) {
    case "mail_send_disabled": return "当前组织或账号没有发信权限。";
    case "preview_unavailable": return "预览已过期或已使用，请先核对发送记录。";
    case "send_busy": return "邮箱正在处理其他发送请求，请稍后再试。";
    case "smtp_unsupported": return "暂不支持此邮箱的发信服务。";
    case "forward_incomplete": return "未获取完整正文，请在原邮箱转发。";
    case "attachment_too_large": return "附件超过 8 MiB，请在原邮件中查看。";
    case "ocr_disabled":
    case "ocr_unsupported": return "当前附件未开放文字识别。";
    case "ocr_busy": return "识别任务较多，请稍后再试。";
    case "ocr_timeout":
    case "ocr_unavailable": return "文字识别服务暂不可用，请稍后再试。";
    case "message_not_found": return "找不到这封邮件，请刷新列表后重试。";
    case "message_too_large": return "邮件超过大小限制，请在原邮箱中查看。";
    case "message_unreadable": return "无法解析这封邮件，请在原邮箱中查看。";
    case "imap_auth_failed": return "授权失败，请检查 IMAP 服务和授权码，再重新授权。";
    case "imap_unavailable": return "暂时无法连接邮箱服务器，请稍后重试。";
    case "imap_unsupported": return "暂不支持此邮箱，请检查邮箱域名。";
    case "sync_busy": return "邮箱正在同步，请稍后刷新进度。";
    case "connection_changed":
    case "connection_not_found": return "邮箱连接已变化，请刷新后重试。";
    case "mailhub_database_not_ready": return "邮件数据暂不可用，请稍后刷新。";
    case "mailhub_assistant_changed":
    case "mailhub_memory_missing": return "助手内容已变化，请刷新后重试。";
    case "mailhub_memory_limit": return "个人记忆已达 50 条，删除不再需要的内容后再添加。";
    case "mailhub_reminder_invalid": return "请检查提醒事项和到期时间。";
    case "mailhub_reminder_duplicate": return "此项目在同一时间已有相同的提醒。";
    case "mailhub_reminder_limit": return "日程已达 100 条，请移除不再需要的提醒。";
    case "mailhub_reminder_missing": return "这条提醒已移除，请刷新日程。";
    case "mailhub_project_missing": return "项目已不存在，请刷新项目列表。";
    case "mailhub_share_limit": return "共享数量已达上限（每人 20 条，每个组织 100 条）。请撤回不再需要的快照。";
    case "mailhub_share_changed": return "项目内容已变化。请取消共享，刷新后重新确认。";
    case "mailhub_share_missing": return "这条共享已失效，请刷新共享区。";
    case "mailhub_share_invalid": return "共享内容无效，请刷新项目并重新确认。";
    case "mailhub_share_unavailable": return "组织共享服务暂不可用，请稍后重试。";
    case "mailhub_sharing_disabled": return "当前组织未开放项目共享。";
    case "mail_selection_changed": return "邮件列表有变化，请刷新后重试。";
    case "mailhub_gateway_invalid_result": return "未获得有效的模型结果，请稍后重试。";
    case "mailhub_gateway_unavailable": return "组织 AI 暂不可用，请稍后重试。";
    case "assistant_disabled": return "当前组织尚未启用助手。";
    case "mailhub_gateway_forbidden":
    case "summary_disabled": return "当前组织的模型授权不可用，请联系管理员检查。";
  }
  if (error.name === "TimeoutError") return "等待超时，请刷新确认结果后再试。";
  if (error.code === "invalid_invitation") return "请粘贴完整的 Core 邀请链接或邀请码。";
  if (error.code === "invitation_unavailable") return "邀请不可用，请联系管理员确认邀请是否有效。";
  if (error.code === "session_changed") return "登录状态已变化，请重新加载工作台。";
  switch (error.status) {
    case 401: return "登录已过期，请重新登录。";
    case 403: return "没有访问权限，请联系组织管理员。";
    case 422: return "提交的信息有误，请检查后重试。";
    case 429: return "操作过于频繁，请稍后再试。";
    case 503: return "服务暂不可用，请稍后重试。";
    default: return "请求未完成，请检查网络后重试。";
  }
}

function show(id) {
  for (const page of ["entry", "state", "desk"]) $(page).hidden = id !== page;
  $("profile").hidden = !session;
}

function statusPage(message, retry = false) {
  $("status").textContent = message;
  $("retry").hidden = !retry;
  show("state");
}

function setMode(invite) {
  inspectedInvite = "";
  inviting = invite;
  $("auth").reset();
  $("fields").disabled = false;
  $("auth-error").textContent = "";
  $("auth-title").textContent = invite ? "凭邀请加入组织" : "登录工作台";
  $("intro").textContent = invite
    ? "先核对受邀组织和账号，再设置密码或使用已有平台账号登录。"
    : "使用平台账号登录，查看自己的邮件摘要。";
  $("login-fields").hidden = $("identifier").disabled = invite;
  $("invite-fields").hidden = $("invitation").disabled = $("display-name").disabled = !invite;
  $("verification").hidden = $("code").disabled = true;
  $("password").autocomplete = invite ? "new-password" : "current-password";
  $("password").minLength = invite ? 8 : 1;
  $("password").placeholder = invite ? "设置密码或输入原密码" : "请输入平台密码";
  $("prompt").textContent = invite ? "已加入组织？" : "收到组织邀请？";
  $("mode").textContent = invite ? "返回登录" : "凭邀请加入";
  $("invite-target").hidden = $("invite-name").hidden = true;
  $("invite-target").textContent = "";
  $("password").disabled = $("password-label").hidden = invite;
  $("submit-text").textContent = invite ? "核对邀请" : "登录";
}

$("invitation").oninput = () => {
  if (!inviting || !inspectedInvite) return;
  const value = $("invitation").value;
  setMode(true);
  $("invitation").value = value;
};
$("check-access").onclick = () => restore();

function clearMail() {
  resetDelivery();
  mailRevision++;
  clearTimeout(searchTimer);
  mailPage = 1;
  mailTotal = 0;
  locateMessage = "";
  $("pagination").hidden = true;
  $("page-info").textContent = "";
  closeCompose();
  $("compose-open").hidden = true;
  closeMessage();
  offlineRevision++;
  offlineBusy = false;
  $("offline").hidden = true;
  $("offline-toggle").onclick = null;
  $("offline-toggle").textContent = $("offline-status").textContent = "";
  clearTimeout(refreshTimer);
  refreshTimer = null;
  mailboxBusy = canBind = false;
  resetBinding();
  resetAssistant();
  $("bind-add").hidden = $("sync-info").hidden = true;
  $("mailbox-title").textContent = "我的邮箱";
  $("mailboxes").open = false;
  $("connection-status").textContent = "";
  $("connection-status").className = "";
  digestRevision++;
  canSummarize = false;
  $("digest").hidden = true;
  $("brief").textContent = "";
  $("summarize").onclick = null;
  $("organizer").open = false;
  $("organize-form").reset();
  $("organize-form").onsubmit = null;
  resetGroups();
  connections = [];
  messages = [];
  selected = "";
  $("search").value = "";
  $("messages").replaceChildren();
  $("connections").replaceChildren();
  $("count").textContent = $("notice").textContent = "";
  $("content").hidden = $("closed").hidden = true;
}

// Invalidate outstanding reads before removing an account or changing organization.
function clearSession() {
  revision++;
  session = null;
  clearMail();
  setMode(false);
  $("tenant").replaceChildren();
  $("tenant").title = $("name").title = $("name").textContent = "";
  $("profile").hidden = true;
}

function enter(account) {
  clearSession();
  session = account;
  $("name").textContent = account.display_name || account.user_id;
  $("name").title = $("name").textContent;
  $("tenant").title = account.tenant_name;
  $("tenant").add(new Option(account.tenant_name, account.tenant_id));
  for (const workspace of account.workspaces) {
    if (workspace.id !== account.tenant_id) $("tenant").add(new Option(workspace.name, workspace.id));
  }
  $("tenant").disabled = $("tenant").length === 1;
  $("refresh").disabled = false;
  show("desk");
  if (account.enabled) loadMail();
  else $("closed").hidden = false;
}

async function restore(initial = false) {
  clearSession();
  const request = revision;
  statusPage("正在检查登录状态…");
  try {
    const account = await api("account");
    if (request === revision) enter(account);
  } catch (error) {
    if (request !== revision) return;
    if (error.status === 401 || error.status === 403) {
      show("entry");
      if (!initial || error.status === 403) $("auth-error").textContent = reason(error);
    } else statusPage(reason(error), true);
  }
}

async function authenticate(event) {
  event.preventDefault();
  if ($("fields").disabled) return;
  const request = ++revision;
  const payload = { password: $("password").value };
  if (inviting) {
    payload.invitation = $("invitation").value.trim();
    if ($("display-name").value.trim()) payload.display_name = $("display-name").value.trim();
  } else payload.identifier = $("identifier").value.trim();
  if (!$("code").disabled) payload.totp_code = $("code").value.trim();
  $("fields").disabled = true;
  $("auth-error").textContent = "";
  try {
    if (inviting && (!inspectedInvite || inspectedInvite !== payload.invitation)) {
      const info = await api("auth/invite/inspect", {invitation: payload.invitation});
      if (request !== revision) return;
      inspectedInvite = payload.invitation;
      $("invite-target").textContent = "受邀加入「" + info.organization + "」 · " + info.account;
      $("invite-target").hidden = $("invite-name").hidden = false;
      $("password").disabled = $("password-label").hidden = $("fields").disabled = false;
      $("intro").textContent = "新用户请设置至少 8 位密码，已有平台账号请使用原密码。加入后还需管理员单独授权。";
      $("submit-text").textContent = "确认加入并登录";
      $("password").focus();
      return;
    }
    const account = await api(inviting ? "auth/invite" : "auth/login", payload);
    channel?.postMessage("changed");
    if (request === revision) enter(account);
    else restore();
  } catch (error) {
    if (request !== revision) return;
    $("fields").disabled = false;
    $("code").value = "";
    if (error.status === 428) {
      $("verification").hidden = $("code").disabled = false;
      $("submit-text").textContent = "验证并登录";
      $("code").focus();
    } else {
      $("auth-error").textContent = error.status === 401
        ? (payload.totp_code ? "验证失败，请检查密码和动态验证码。" : "登录失败，请检查账号或密码。")
        : reason(error);
      if (payload.totp_code) $("code").focus();
    }
  }
}

async function changeSession(tenant) {
  if (!session) return;
  const key = session.session_key;
  clearSession();
  const request = revision;
  statusPage(tenant ? "正在切换组织…" : "正在退出…");
  try {
    const account = tenant
      ? await api("auth/switch", { tenant_id: tenant }, key)
      : await api("auth/logout", {}, key);
    channel?.postMessage(tenant ? "changed" : "logout");
    if (request !== revision) return restore();
    if (tenant) enter(account);
    else show("entry");
  } catch (error) {
    if (request !== revision) return;
    if (error.status === 401) show("entry");
    else statusPage((tenant ? "切换未完成。" : "未确认退出，请重新检查登录状态。") + reason(error), true);
  }
}

async function loadMail(background = false, browsing = false) {
  if (!session || mailboxBusy) return;
  clearTimeout(searchTimer);
  clearTimeout(refreshTimer);
  refreshTimer = null;
  const request = ++mailRevision;
  const key = session.session_key;
  const initial = $("content").hidden;
  const query = new URLSearchParams({page: mailPage});
  if (selected) query.set("connection_id", selected);
  if ($("search").value.trim()) query.set("q", $("search").value.trim());
  if (locateMessage) query.set("locate", locateMessage);
  $("refresh").disabled = true;
  $("notice").textContent = "";
  if (initial) statusPage("正在加载邮件摘要…");
  try {
    const [boxes, summaries] = await Promise.all([
      api("mail/connections", undefined, key), api("mail/messages?" + query, undefined, key),
    ]);
    if (request !== mailRevision) return;
    const recent = summaries.data.slice(0, 50);
    const mailChanged = JSON.stringify(messages) !== JSON.stringify(recent) || summaries.total !== mailTotal;
    const boxChanged = JSON.stringify(connections) !== JSON.stringify(boxes.data);
    const capabilitiesChanged = canBind !== (boxes.can_bind === true) || canSummarize !== (summaries.can_summarize === true);
    connections = boxes.data;
    canBind = boxes.can_bind === true;
    canSummarize = summaries.can_summarize === true;
    if (selected && !connections.some(box => box.connection_id === selected)) return choose("");
    mailTotal = summaries.total;
    mailPage = summaries.page;
    messages = recent;
    configureDelivery(boxes);
    $("compose-open").hidden = !canSummarize && !senders().length;
    if (!canSummarize) closeCompose();
    if (!canBind) resetBinding();
    $("bind-add").hidden = !canBind;
    $("sync-info").hidden = !canBind || !boxes.sync_interval_seconds;
    $("sync-info").textContent = "登录且有权限时，每 " + boxes.sync_interval_seconds / 60 + " 分钟同步一次邮件头。默认在退出或会话过期后暂停。";
    if (!browsing && (initial || !background || !$("offline").hidden)) updateOffline();
    if (openedMessage && !recent.some(item => item.message_id === openedMessage.id && item.can_open)) closeMessage();
    if (initial) $("mailboxes").open = !summaries.can_assist || !connections.length;
    if ((!background && !browsing) || boxChanged || capabilitiesChanged) renderConnections();
    if (!background || mailChanged || capabilitiesChanged || locateMessage) renderMessages();
    if (locateMessage) {
      revealSource(locateMessage);
      locateMessage = "";
    }
    $("content").hidden = false;
    if (summaries.can_assist === true) {
      if ($("pages").hidden) {
        $("pages").hidden = $("frontdesk").hidden = false;
        $("content").classList.add("with-assistant");
        selectPage("mail");
      }
      if (!assistantBusy && (!assistant || boxChanged || (!browsing && (!background || mailChanged || assistant.tracking)))) runAssistant();
    } else resetAssistant();
  } catch (error) {
    if (request !== mailRevision) return;
    locateMessage = "";
    if (browsing) $("count").textContent = "加载失败，请刷新重试。";
    if (error.status === 401 || error.code === "session_changed") {
      clearSession();
      if (error.status === 401) {
        $("auth-error").textContent = reason(error);
        show("entry");
      } else statusPage(reason(error), true);
      return;
    }
    if (error.status === 403) {
      clearMail();
      $("closed").hidden = false;
    }
    else $("notice").textContent = reason(error);
  }
  $("refresh").disabled = false;
  show("desk");
  if (canBind || assistant?.tracking) refreshTimer = setTimeout(() => loadMail(true), 60000);
}

const providers = { gmail: "Gmail", microsoft_graph: "Microsoft", imap_smtp: "IMAP", sandbox: "沙盒" };
const states = {
  active: "已连接", pending_authorization: "待授权", degraded: "连接异常",
  reauthorization_required: "需重新授权", revoked: "已撤销", deleting: "删除中", deleted: "已删除",
};

function browseMail(page, delay = 0, locate = "") {
  clearTimeout(searchTimer);
  clearTimeout(refreshTimer);
  if (!mailboxBusy) mailRevision++;
  mailPage = page;
  locateMessage = locate;
  messages = [];
  digestRevision++;
  $("messages").replaceChildren();
  $("empty").hidden = $("digest").hidden = $("pagination").hidden = true;
  $("count").textContent = "正在加载邮件…";
  if (delay) searchTimer = setTimeout(() => loadMail(false, true), delay);
  else loadMail(false, true);
}

function choose(id, locate = "") {
  selected = id;
  for (const button of $("connections").querySelectorAll("[aria-pressed]")) {
    button.setAttribute("aria-pressed", String(button.value === selected));
  }
  updateMailboxTitle();
  browseMail(1, 0, locate);
}

function updateMailboxTitle() {
  const box = connections.find(item => item.connection_id === selected);
  $("mailbox-title").textContent = box?.email_address || "我的邮箱 · " + connections.length;
}

function renderConnections() {
  updateMailboxTitle();
  $("connections").replaceChildren();
  function add(id, label, info) {
    const row = element("div", null, "box");
    const button = element("button", null, "filter");
    const copy = element("span", label);
    if (info) copy.append(element("small", info));
    button.append(icon(id ? "mail" : "inbox"), copy);
    button.value = id;
    button.setAttribute("aria-pressed", String(id === selected));
    button.onclick = () => choose(id);
    row.append(button);
    $("connections").append(row);
    return row;
  }
  add("", "全部邮箱");
  for (const box of connections) {
    const provider = providers[box.provider] || box.provider;
    const row = add(box.connection_id, box.email_address, provider + " · " + (states[box.status] || box.status));
    if (!canBind || !box.sync) continue;
    const sync = box.sync;
    const last = sync.last_sync_at ? "上次同步 " + new Date(sync.last_sync_at).toLocaleString("zh-CN") : "尚未完成首次同步";
    row.append(element("p", last, "last-sync"));
    const done = Math.max(0, sync.visible - sync.remaining);
    if (sync.visible) {
      const progress = element("progress");
      progress.max = sync.visible;
      progress.value = done;
      progress.setAttribute("aria-label", "已同步邮件");
      row.append(progress);
    }
    row.append(element("p", "共 " + sync.total + " 封，IMAP 可见 " + sync.visible + " 封"),
      element("p", "已同步 " + done + " 封，待同步 " + sync.remaining + " 封"));
    if (sync.total > sync.visible) row.append(element("p", "部分历史邮件未向 IMAP 开放，可检查邮箱的客户端收取范围。"));
    if (sync.error) row.append(element("p", reason({code: sync.error}), "error"));
    const actions = element("div", null, "actions");
    for (const [action, label] of [["sync", "同步"], ["reauthorize", "重新授权"], ["disconnect", "解绑"]]) {
      const button = element("button", label);
      button.dataset.action = action;
      button.disabled = mailboxBusy || (action === "sync" && sync.error === "imap_auth_failed");
      button.onclick = () => {
        if (action === "reauthorize") return openBinding(box.email_address);
        if (action === "disconnect" && !confirm("解绑 " + box.email_address + " 后将停止同步并清除授权码，已同步的历史记录保留。确定解绑吗？")) return;
        changeMailbox(action, {connection_id: box.connection_id});
      };
      actions.append(button);
    }
    row.append(actions);
  }
}

function resetBinding() {
  $("bind-dialog").close();
  $("bind-form").reset();
  $("bind-add").disabled = mailboxBusy;
}

function openBinding(email = "") {
  if (!canBind || mailboxBusy) return;
  resetBinding();
  $("bind-title").textContent = email ? "重新授权" : "绑定邮箱";
  $("bind-submit").textContent = email ? "确认授权" : "确认绑定";
  $("bind-email").value = email;
  $("bind-email").readOnly = !!email;
  $("bind-dialog").showModal();
  $(email ? "bind-code" : "bind-email").focus();
}

async function changeMailbox(action, payload) {
  if (!session || !canBind || mailboxBusy) return;
  const request = ++mailRevision;
  clearTimeout(refreshTimer);
  mailboxBusy = $("refresh").disabled = true;
  resetBinding();
  $("mailboxes").open = true;
  renderConnections();
  const status = $("connection-status");
  status.className = "";
  status.textContent = {bind: "正在验证邮箱授权…", sync: "正在同步邮件头…", disconnect: "正在解绑…"}[action];
  try {
    await api("mail/" + action, payload, session.session_key);
    if (request !== mailRevision) return;
    if (action === "disconnect") resetAssistant();
    status.textContent = {bind: "邮箱已授权。", sync: "本次同步已完成。", disconnect: "已解绑并清除授权码。"}[action];
  } catch (error) {
    if (request !== mailRevision) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    status.textContent = error.code === "invalid_request" && action === "bind"
      ? "请检查邮箱地址和授权码，授权码中不能包含空格。" : reason(error);
    status.className = "error";
  }
  mailboxBusy = $("bind-add").disabled = false;
  renderConnections();
  await loadMail();
}

async function updateOffline(enabled) {
  if (!session || offlineBusy) return;
  const request = ++offlineRevision;
  const toggle = $("offline-toggle");
  const status = $("offline-status");
  if (enabled !== undefined) {
    offlineBusy = toggle.disabled = true;
    status.textContent = "正在更新离线同步设置…";
  }
  try {
    const state = await api("offline", enabled === undefined ? undefined : {enabled}, session.session_key);
    if (request !== offlineRevision) return;
    $("offline").hidden = !state.available && !state.enabled;
    toggle.textContent = state.enabled ? "停止离线同步" : "开启 7 天离线同步";
    toggle.onclick = () => updateOffline(!state.enabled);
    status.textContent = state.enabled
      ? (state.available ? "已开启，有效期至 " : "服务暂不可用，授权有效期至 ") + new Date(state.expires_at).toLocaleString("zh-CN")
      : "已关闭，退出后将暂停同步。";
  } catch (error) {
    if (request !== offlineRevision) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    $("offline").hidden = error.status === 404;
    status.textContent = "未能确认离线同步状态。" + reason(error);
    toggle.textContent = "重新检查";
    toggle.onclick = () => updateOffline();
  } finally {
    if (request === offlineRevision) offlineBusy = toggle.disabled = false;
  }
}

function closeMessage() {
  openedMessage = null;
  $("message-write").hidden = $("consult-edit").hidden = true;
  $("consult-edit").onclick = null;
  $("message-dialog").close();
  $("consult").hidden = $("consult-copy").hidden = true;
  $("consult-input").value = "";
  for (const id of ["message-title", "message-meta", "message-body", "message-files", "message-status",
    "consult-status", "consult-result"]) $(id).replaceChildren();
}

function showMessageError(message, error, status) {
  if (message !== openedMessage) return;
  if (error.status === 401 || error.code === "session_changed") return restore();
  $(status).textContent = reason(error);
}

async function openMessage(item) {
  const message = {id: item.message_id, item, path: "mail/messages/" + encodeURIComponent(item.message_id)};
  openedMessage = message;
  $("message-title").textContent = item.subject || "（无主题）";
  $("message-status").textContent = "正在读取正文和附件…";
  $("message-original").disabled = false;
  $("message-dialog").showModal();
  $("message-dialog").scrollTop = 0;
  try {
    const detail = await api(message.path, undefined, session.session_key);
    if (message !== openedMessage) return;
    $("message-status").textContent = "";
    $("message-title").textContent = detail.subject || "（无主题）";
    $("message-meta").textContent = (detail.sender_address || "未知发件人") + " · " + new Date(detail.received_at).toLocaleString("zh-CN");
    $("message-body").textContent = detail.body_text || "没有可显示的正文。";
    const labels = {extracted: "已提取文本", truncated: "仅显示节选", unreadable: "无法读取",
      unsupported: "暂不支持此格式", needs_ocr: "需要文字识别"};
    for (const file of detail.attachments) {
      const title = element(file.text ? "summary" : "div", null, "file-info");
      const name = element("span");
      name.append("附件 " + file.index + " · ", element("bdi", file.filename || "未命名附件"),
        element("small", file.size.toLocaleString("zh-CN") + " 字节 · " + (labels[file.status] || "未提取文本")));
      title.append(icon("clip"), name);
      if (file.text) {
        const row = element("details");
        title.append(icon("down", "chevron"));
        const excerpt = element("div", file.text);
        excerpt.tabIndex = 0;
        row.append(title, excerpt);
        $("message-files").append(row);
      } else $("message-files").append(title);
      addRecognition(file, message);
    }
    $("consult").hidden = $("pages").hidden;
    $("message-write").hidden = !senders().some(box => box.connection_id === item.connection_id);
    setConsultBusy(false);
  } catch (error) {
    showMessageError(message, error, "message-status");
  }
}

async function downloadMessage() {
  const message = openedMessage;
  $("message-original").disabled = true;
  $("message-status").textContent = "正在获取原邮件…";
  try {
    const blob = await api(message.path + "/original", undefined, session.session_key, true);
    if (message !== openedMessage) return;
    const link = element("a");
    link.href = URL.createObjectURL(blob);
    link.download = "mail.eml";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 30000);
    $("message-status").textContent = "已请求浏览器下载原邮件，请谨慎打开附件。";
  } catch (error) {
    showMessageError(message, error, "message-status");
  } finally {
    if (message === openedMessage) $("message-original").disabled = false;
  }
}

function setConsultBusy(busy) {
  $("consult-input").readOnly = busy;
  for (const button of $("consult").querySelectorAll(".bar button")) button.disabled = busy;
}

async function consult(action) {
  const message = openedMessage;
  const input = $("consult-input");
  const text = input.value.trim();
  const status = $("consult-status");
  if (action === "ask" && !text) {
    status.textContent = "请输入想问的问题。";
    return input.focus();
  }
  setConsultBusy(true);
  $("consult-edit").hidden = true;
  status.textContent = {ask: "正在分析这封邮件…", reply: "正在生成回复草稿…", forward: "正在生成转发说明…"}[action];
  $("consult-copy").hidden = true;
  $("consult-result").textContent = "";
  try {
    const result = await api("mail/consult", {message_id: message.id, action, text}, session.session_key);
    if (message !== openedMessage) return;
    status.textContent = {ask: "Frontdesk 的回答", reply: "回复草稿 · 未发送", forward: "转发说明 · 未转发"}[action];
    $("consult-result").textContent = result.text;
    $("consult-edit").hidden = action === "ask" || $("message-write").hidden;
    $("consult-edit").onclick = () => editDelivery(action, message.item, result.text);
    $("consult-copy").hidden = false;
    status.scrollIntoView({block: "nearest"});
  } catch (error) {
    showMessageError(message, error, "consult-status");
  } finally {
    if (message === openedMessage) setConsultBusy(false);
  }
}

$("message-close").onclick = $("message-dialog").oncancel = closeMessage;
$("message-original").onclick = downloadMessage;
$("consult-ask").onclick = () => consult("ask");
$("consult-reply").onclick = () => consult("reply");
$("consult-forward").onclick = () => consult("forward");
$("consult-copy").onclick = () => copyResult("consult");
$("compose-copy").onclick = () => copyResult("compose");

async function copyResult(prefix) {
  const node = $(prefix + "-result");
  const status = $(prefix + "-status");
  const result = node.textContent;
  const token = node.firstChild;
  try {
    await navigator.clipboard.writeText(result);
    if (node.firstChild === token) status.textContent = "已复制到剪贴板。";
  } catch {
    if (node.firstChild === token) status.textContent = "无法访问剪贴板，请手动选择并复制。";
  }
}

function closeCompose() {
  composeRevision++;
  $("compose-dialog").close();
  $("compose-form").reset();
  $("compose-result").textContent = $("compose-status").textContent = "";
  $("compose-copy").hidden = true;
  $("compose-input").readOnly = $("compose-submit").disabled = false;
}

$("compose-open").onclick = () => {
  if (!canSummarize) return editDelivery("compose");
  $("compose-edit").hidden = !senders().length;
  $("compose-dialog").showModal();
  $("compose-input").focus();
};
$("compose-close").onclick = $("compose-dialog").oncancel = closeCompose;
$("compose-form").onsubmit = async event => {
  event.preventDefault();
  const input = $("compose-input");
  const text = input.value.trim();
  const status = $("compose-status");
  if (!text) {
    status.textContent = "请输入新邮件要求。";
    return input.focus();
  }
  const request = ++composeRevision;
  input.readOnly = $("compose-submit").disabled = true;
  $("compose-copy").hidden = true;
  $("compose-result").textContent = "";
  status.textContent = "正在生成新邮件草稿…";
  try {
    const result = await api("mail/compose", {text}, session.session_key);
    if (request !== composeRevision) return;
    status.textContent = "新邮件草稿 · 未发送";
    $("compose-result").textContent = result.text;
    $("compose-edit").hidden = !senders().length;
    $("compose-copy").hidden = false;
    status.scrollIntoView({block: "nearest"});
  } catch (error) {
    if (request !== composeRevision) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    status.textContent = reason(error);
  } finally {
    if (request === composeRevision) input.readOnly = $("compose-submit").disabled = false;
  }
};

function messageRow(message) {
  const unread = !message.header_only && message.is_read === false;
  const row = element("details", null, unread ? "unread" : "");
  row.dataset.id = message.message_id;
  const summary = element("summary");
  const sender = message.sender_address || "未知发件人";
  const subject = message.subject || "（无主题）";
  const received = new Date(message.received_at);
  const today = received.toDateString() === new Date().toDateString();
  const short = today
    ? received.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : received.toLocaleDateString("zh-CN");
  const time = element("time", short);
  time.dateTime = message.received_at;
  const read = message.header_only || message.is_read == null ? "未同步" : message.is_read ? "已读" : "未读";
  const avatar = element("span", Array.from(sender)[0].toUpperCase(), "avatar");
  avatar.setAttribute("aria-label", read);
  avatar.setAttribute("role", "img");
  avatar.title = read;
  const copy = element("span", null, "copy");
  copy.append(element("bdi", sender, "sender truncate"), time, element("bdi", subject, "subject truncate"));
  if (!message.header_only && message.attachment_count) {
    const attachments = element("span", null, "attachments");
    attachments.append(icon("clip"), String(message.attachment_count));
    attachments.title = message.attachment_count + " 个附件";
    copy.append(attachments);
  }
  summary.append(avatar, copy, icon("down", "chevron"));
  const fields = element("dl");
  const box = connections.find(item => item.connection_id === message.connection_id);
  for (const [label, value] of [
    ["主题", subject], ["发件人", sender], ["收件人", message.header_only ? "未同步" : message.recipient_addresses?.join("、") || "未提供"],
    ["接收时间", received.toLocaleString("zh-CN")], ["所属邮箱", box?.email_address || "未提供"],
    ["状态", read], ["附件", message.header_only || message.attachment_count == null ? "未同步" : message.attachment_count + " 个"],
  ]) fields.append(element("dt", label), element("dd", value));
  row.append(summary, fields);
  if (message.can_open) {
    const open = element("button", "查看正文和附件", "outline");
    open.dataset.action = "open";
    open.setAttribute("aria-haspopup", "dialog");
    open.onclick = () => openMessage(message);
    fields.append(element("dt", "原邮件"), element("dd"));
    fields.lastChild.append(open);
  }
  return row;
}

function renderMessages() {
  const term = $("search").value.trim();
  const filtered = messages;
  const unread = filtered.filter(item => !item.header_only && item.is_read === false).length;
  digestRevision++;
  $("brief").textContent = "";
  $("digest").hidden = !canSummarize || !filtered.length;
  $("summarize").disabled = false;
  $("summarize").onclick = () => summarize(filtered);
  resetGroups();
  $("organize-form").onsubmit = event => {
    event.preventDefault();
    organize(filtered);
  };
  const partial = filtered.some(item => item.header_only || item.is_read == null);
  const pages = Math.ceil(mailTotal / 50);
  $("pagination").hidden = pages <= 1;
  $("page-prev").disabled = mailPage <= 1;
  $("page-next").disabled = mailPage >= pages;
  $("page-info").textContent = mailPage + " / " + pages;
  $("count").textContent = "共 " + mailTotal + " 封" + (partial ? " · 本页含仅同步邮件头的记录" : " · 本页 " + unread + " 封未读");
  const expanded = new Set([...$("messages").querySelectorAll("details[open]")].map(row => row.dataset.id));
  $("messages").replaceChildren(...filtered.map(message => {
    const row = messageRow(message);
    row.open = expanded.has(message.message_id);
    return row;
  }));
  $("empty").hidden = filtered.length > 0;
  if (filtered.length) return;
  const narrowed = Boolean(term || selected);
  $("clear").hidden = !narrowed;
  if (narrowed) {
    $("empty-title").textContent = "没有匹配的邮件";
    $("hint").textContent = "请更换关键词或选择其他邮箱。";
  } else if (!connections.length) {
    $("empty-title").textContent = "还没有邮箱连接";
    $("hint").textContent = canBind ? "点击「绑定邮箱」，使用 IMAP 授权码接入邮箱。" : "请联系组织管理员为你的账号接入邮箱，完成后刷新查看。";
  } else {
    $("empty-title").textContent = "暂无邮件摘要";
    $("hint").textContent = "请检查邮箱连接状态或稍后刷新。";
  }
}

function resetGroups() {
  $("organize-input").readOnly = $("organize").disabled = false;
  $("organize-status").textContent = "";
  $("groups").replaceChildren();
}

async function organize(filtered) {
  const text = $("organize-input").value.trim();
  if (!text) {
    $("organize-status").textContent = "请输入整理要求。";
    return $("organize-input").focus();
  }
  const version = digestRevision;
  $("organize-input").readOnly = $("organize").disabled = true;
  $("groups").replaceChildren();
  $("organize-status").textContent = "正在整理 " + filtered.length + " 封邮件的主题…";
  try {
    const result = await api("mail/organize", {message_ids: filtered.map(item => item.message_id), text}, session.session_key);
    if (version !== digestRevision) return;
    for (const group of result.groups) {
      const card = element("article");
      card.append(element("h3", group.name), prose(group.summary));
      for (const id of group.message_ids) {
        const mail = filtered.find(item => item.message_id === id);
        if (!mail) continue;
        const link = element("button", mail.subject || "（无主题）");
        link.onclick = () => mail.can_open ? openMessage(mail) : revealSource(id);
        card.append(link);
      }
      $("groups").append(card);
    }
    $("organize-status").textContent = result.groups.length ? "已整理为 " + result.groups.length + " 组。" : "未找到符合要求的邮件。";
  } catch (error) {
    if (version !== digestRevision) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    $("organize-status").textContent = reason(error);
  } finally {
    if (version === digestRevision) $("organize-input").readOnly = $("organize").disabled = false;
  }
}

async function summarize(filtered) {
  const version = digestRevision;
  const request = revision;
  $("summarize").disabled = true;
  $("brief").textContent = "正在整理 " + filtered.length + " 封邮件的主题…";
  try {
    const reply = await api("mail/digest", { message_ids: filtered.map(item => item.message_id) }, session.session_key);
    if (version !== digestRevision || request !== revision) return;
    $("brief").textContent = reply.text;
  } catch (error) {
    if (version !== digestRevision || request !== revision) return;
    if (["mailhub_gateway_forbidden", "summary_disabled"].includes(error.code)) {
      $("brief").textContent = "当前组织的模型授权不可用，请联系管理员检查。";
      return;
    }
    if ([401, 403].includes(error.status) || error.code === "session_changed") return restore();
    $("brief").textContent = error.code === "mail_selection_changed"
      ? "邮件列表有变化，请刷新后重新筛选。" : reason(error);
  } finally {
    if (version === digestRevision && request === revision) $("summarize").disabled = false;
  }
}

function selectPage(view) {
  if (view === "chat" && !compact.matches) view = "mail";
  $("content").dataset.view = view;
  for (const name of ["chat", "mail", "project"]) {
    $(name + "-tab").setAttribute("aria-pressed", String(view === name));
  }
  $("desk-title").textContent = {mail: "我的邮件", project: "我的项目", chat: "邮件助手"}[view];
  $("mail-panel").hidden = view !== "mail";
  $("project-panel").hidden = view !== "project";
  if (view === "chat") $("chat").scrollTop = $("chat").scrollHeight;
}

function resetAssistant() {
  resetSharing();
  closeProject();
  clearInterval(reminderTimer);
  $("agenda").hidden = $("due-count").hidden = true;
  $("due-count").textContent = "";
  $("due-count").removeAttribute("aria-label");
  $("reminders").replaceChildren();
  if (!$("consult").hidden) closeMessage();
  assistantRevision++;
  assistant = null;
  assistantBusy = false;
  $("content").classList.remove("with-assistant");
  $("pages").hidden = $("frontdesk").hidden = true;
  selectPage("mail");
  for (const id of ["chat", "memories", "memory-count", "projects", "assistant-status", "project-status"]) {
    $(id).replaceChildren();
  }
  $("memory").open = false;
  $("tracking").setAttribute("aria-checked", "false");
  $("ask-form").reset();
  $("memory-form").reset();
}

// Convert simple, line-oriented headings and lists without interpreting HTML.
function prose(text) {
  const block = element("div", null, "prose");
  let list;
  for (const line of text.split(/\r?\n/)) {
    const item = line.match(/^\s*([-*•]|\d+[.)、])\s+(.+)/);
    const title = line.match(/^#{1,6}\s+(.+)/);
    let node;
    if (item) {
      const tag = /^\d/.test(item[1]) ? "ol" : "ul";
      if (list?.localName !== tag) {
        list = element(tag);
        block.append(list);
      }
      node = element("li");
      list.append(node);
    } else {
      list = null;
      if (!line.trim()) continue;
      node = element(title ? "h3" : "p");
      block.append(node);
    }
    const parts = (item?.[2] || title?.[1] || line).split(/\*\*(.+?)\*\*/);
    parts.forEach((part, i) => node.append(i % 2 ? element("strong", part) : document.createTextNode(part)));
  }
  return block;
}

function renderChat() {
  const log = $("chat");
  log.replaceChildren();
  if (!assistant.chat.length) {
    const empty = element("div", null, "welcome");
    empty.append(icon("spark"), element("h3", "今天有哪些邮件值得关注？"),
      element("p", "可以按项目梳理进展，也可以请我找出主题中提到的截止日期。"));
    log.append(empty);
  }
  for (const entry of assistant.chat) {
    const user = entry.role === "user";
    const turn = element("div", null, user ? "question" : "answer");
    turn.append(element("strong", user ? "我" : "Frontdesk"), user ? element("div", entry.text) : prose(entry.text));
    log.append(turn);
  }
  log.scrollTop = log.scrollHeight;
}

function renderMemories() {
  $("memory-count").textContent = assistant.memories.length;
  $("memories").replaceChildren();
  for (const memory of assistant.memories) {
    const row = element("li");
    const remove = element("button", "删除");
    remove.onclick = () => runAssistant("forget", memory.id);
    row.append(element("span", memory.text), remove);
    $("memories").append(row);
  }
}

function openSource(id) {
  selectPage("mail");
  $("search").value = "";
  choose("", id);
}

function revealSource(id) {
  const row = [...$("messages").children].find(item => item.dataset.id === id);
  if (!row) {
    $("notice").textContent = reason({code: "message_not_found"});
    return;
  }
  row.open = true;
  row.querySelector("summary").focus();
  row.scrollIntoView({block: "center"});
}

function closeProject() {
  activeProject = null;
  $("project-dialog").close();
  $("schedule-form").reset();
  for (const id of ["project-title", "project-dialog-status", "review-result"]) $(id).replaceChildren();
}

async function projectDialog(project, action) {
  const context = {id: project.id, action};
  activeProject = context;
  $("project-action").textContent = action === "schedule" ? "添加提醒" : "交叉复核";
  $("project-title").textContent = project.name;
  $("schedule-form").hidden = action !== "schedule";
  $("project-dialog").showModal();
  $("project-dialog").scrollTop = 0;
  if (action === "schedule") return $("schedule-title").focus();
  const status = $("project-dialog-status");
  status.textContent = "两位 AI 正在根据项目来源分别复核进展与风险…";
  try {
    const review = await api("assistant/review", {project_id: project.id}, session.session_key);
    if (activeProject !== context) return;
    status.textContent = "仅依据已有项目来源，未修改项目。请对照原邮件核实。";
    $("review-result").append(element("h3", "进展复核"), prose(review.progress),
      element("h3", "风险复核"), prose(review.risks));
  } catch (error) {
    if (activeProject !== context) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    status.textContent = reason(error);
  }
}

$("project-close").onclick = $("project-dialog").oncancel = closeProject;
$("schedule-form").onsubmit = event => {
  event.preventDefault();
  const title = $("schedule-title").value.trim();
  const due = new Date($("schedule-due").value);
  if (!title || !Number.isFinite(due.getTime())) {
    $("project-dialog-status").textContent = "请填写提醒事项和有效的到期时间。";
    return;
  }
  runAssistant("schedule", JSON.stringify({project_id: activeProject.id, title, due_at: due.toISOString()}));
};

function updateDueCount() {
  let count = 0;
  for (const time of $("reminders").querySelectorAll("time")) {
    const remaining = Date.parse(time.dateTime) - Date.now();
    const state = remaining <= 0 ? "已逾期" : remaining <= 86400000 ? "24 小时内到期" : "";
    time.nextSibling.textContent = state;
    if (state) count++;
  }
  $("due-count").hidden = !count;
  $("due-count").textContent = String(count);
  $("due-count").setAttribute("aria-label", count + " 条临期或逾期提醒");
}

function renderReminders() {
  clearInterval(reminderTimer);
  $("reminders").replaceChildren();
  for (const reminder of assistant.reminders || []) {
    const project = assistant.projects.find(item => item.id === reminder.project_id);
    if (!project) continue;
    const row = element("li");
    const info = element("div");
    const time = element("time", new Date(reminder.due_at).toLocaleString("zh-CN", {dateStyle: "medium", timeStyle: "short"}));
    time.dateTime = reminder.due_at;
    info.append(element("strong", reminder.title), element("p", project.name), time, element("span"));
    const dismiss = element("button", "移除提醒");
    dismiss.dataset.action = "dismiss";
    dismiss.onclick = () => runAssistant("dismiss", reminder.id);
    const calendar = element("button", "导出日历");
    calendar.onclick = () => exportReminder(reminder);
    const actions = element("div", null, "bar");
    actions.append(calendar, dismiss);
    row.append(info, actions);
    $("reminders").append(row);
  }
  $("agenda").hidden = !$("reminders").childElementCount;
  updateDueCount();
  if (!$("agenda").hidden) reminderTimer = setInterval(updateDueCount, 60000);
}

function closeShare() {
  sharePreview = null;
  $("share-dialog").close();
  $("share-preview").replaceChildren();
  $("share-status").textContent = $("share-tenant").textContent = "";
}

function resetSharing() {
  shareRevision++;
  clearTimeout(expiryTimer);
  sharing = sharedLoaded = false;
  closeShare();
  $("shared").hidden = true;
  $("shared").open = false;
  $("shared-list").replaceChildren();
  $("shared-status").textContent = "";
  $("shared-refresh").disabled = $("share-cancel").disabled = $("share-confirm").disabled = false;
}

function sharedContent(item) {
  const content = element("div", null, "shared-content");
  content.append(element("h3", item.name), element("h4", "项目摘要"), element("div", item.summary),
    element("h4", "待办事项"));
  const list = element("ul");
  for (const task of item.todos) list.append(element("li", task));
  content.append(list.childElementCount ? list : element("div", "无"));
  return content;
}

function previewShare(project) {
  if (assistant?.can_share !== true || sharing) return;
  sharePreview = {project_id: project.id, name: project.name, summary: project.summary, todos: [...project.todos]};
  $("share-preview").replaceChildren(sharedContent(sharePreview));
  $("share-tenant").textContent = session.tenant_name;
  $("share-dialog").showModal();
  $("share-dialog").scrollTop = 0;
}

function renderShared(items, message = "") {
  clearTimeout(expiryTimer);
  const now = Date.now();
  const current = items.filter(item => Date.parse(item.expires_at) > now);
  $("shared-list").replaceChildren();
  $("shared-status").textContent = message + (current.length ? "" : "暂无共享项目。");
  for (const item of current) {
    const card = element("article");
    const footer = element("div", null, "digest-bar");
    const expiry = new Date(item.expires_at).toLocaleString("zh-CN");
    footer.append(element("span", (item.mine === true ? "我共享的 · " : "") + expiry + " 到期"));
    if (item.mine === true) {
      const revoke = element("button", "撤回共享");
      revoke.dataset.action = "revoke";
      revoke.onclick = () => updateShared("revoke", {id: item.id});
      footer.append(revoke);
    }
    card.append(sharedContent(item), footer);
    $("shared-list").append(card);
  }
  if (current.length) {
    const expiry = Math.min(...current.map(item => Date.parse(item.expires_at)));
    expiryTimer = setTimeout(() => renderShared(current), Math.min(2147483647, expiry - now + 1));
  }
}

function setSharingBusy(busy) {
  sharing = busy;
  $("shared-refresh").disabled = $("share-confirm").disabled = $("share-cancel").disabled = busy;
  for (const button of document.querySelectorAll("#shared-list button, #projects [data-action=share]")) {
    button.disabled = busy || (assistantBusy && button.dataset.action === "share");
  }
}

async function updateShared(action, payload) {
  if (assistant?.can_share !== true || sharing) return;
  if (action === "shared") {
    clearTimeout(expiryTimer);
    $("shared-list").replaceChildren();
  }
  const version = ++shareRevision;
  const status = $(action === "share" ? "share-status" : "shared-status");
  status.textContent = {shared: "正在加载共享区…", share: "正在共享…", revoke: "正在撤回…"}[action];
  setSharingBusy(true);
  try {
    const result = await api("assistant/" + action, payload, session.session_key);
    if (version !== shareRevision) return;
    sharedLoaded = true;
    renderShared(result.data, {shared: "", share: "已共享项目快照。", revoke: "已撤回共享。"}[action]);
    if (action === "share") {
      closeShare();
      $("shared").open = true;
      $("shared").scrollIntoView({block: "start"});
    }
  } catch (error) {
    if (version !== shareRevision) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    if (error.status === 403) {
      assistant.can_share = false;
      renderProjects();
      $("project-status").textContent = reason(error);
      return;
    }
    status.textContent = reason(error);
  } finally {
    if (version === shareRevision) setSharingBusy(false);
  }
}

$("shared").ontoggle = () => {
  if (!$("shared").open) {
    sharedLoaded = false;
    clearTimeout(expiryTimer);
    $("shared-list").replaceChildren();
  }
  else if (!sharedLoaded) updateShared("shared");
};
$("shared-refresh").onclick = () => updateShared("shared");
$("share-cancel").onclick = closeShare;
$("share-dialog").oncancel = event => {
  if (sharing) event.preventDefault();
  else closeShare();
};
$("share-confirm").onclick = () => {
  if (sharePreview) updateShared("share", {...sharePreview, confirmed: true});
};

function renderProjects() {
  if (assistant.can_share === true) $("shared").hidden = false;
  else resetSharing();
  if (activeProject && !assistant.projects.some(project => project.id === activeProject.id)) closeProject();
  renderReminders();
  const expanded = new Set([...$("projects").querySelectorAll("details[open]")].map(row => row.dataset.id));
  $("tracking").setAttribute("aria-checked", String(assistant.tracking));
  $("projects").replaceChildren();
  if (!assistant.projects.length) {
    const empty = element("div", null, "welcome");
    empty.append(icon("folder"), element("h3", "暂时没有项目"),
      element("p", assistant.tracking ? "已开启自动跟踪。你也可以手动整理最近的邮件主题。" : "点击「手动整理」从邮件主题中提取项目，或开启自动跟踪。"));
    $("projects").append(empty);
  }
  for (const project of assistant.projects) {
    const card = element("article");
    card.append(element("h3", project.name), prose(project.summary));
    if (project.todos.length) {
      const tasks = element("ul");
      for (const task of project.todos) tasks.append(element("li", task));
      card.append(element("h4", "待办事项"), tasks);
    }
    if (project.sources.length) {
      const sources = element("details");
      sources.dataset.id = project.id;
      sources.open = expanded.has(project.id);
      const title = element("summary", "来源邮件 · " + project.sources.length);
      title.append(icon("down", "chevron"));
      sources.append(title);
      for (const source of project.sources) {
        const link = element("button", source.subject || "（无主题）");
        link.onclick = () => openSource(source.message_id);
        sources.append(link);
      }
      card.append(sources);
    }
    const actions = element("div", null, "bar");
    for (const [action, label] of [["schedule", "添加提醒"], ["review", "交叉复核"]]) {
      const button = element("button", label, "outline");
      button.dataset.action = action;
      button.setAttribute("aria-haspopup", "dialog");
      button.onclick = () => projectDialog(project, action);
      actions.append(button);
    }
    if (assistant.can_share === true) {
      const share = element("button", "共享项目", "outline");
      share.dataset.action = "share";
      share.setAttribute("aria-haspopup", "dialog");
      share.onclick = () => previewShare(project);
      actions.append(share);
    }
    card.append(actions);
    $("projects").append(card);
  }
}

function setAssistantState(busy, message, failed = false, projectAction = false) {
  assistantBusy = busy;
  for (const id of ["ask", "remember", "clear-chat", "tracking", "update-projects"]) {
    $(id).disabled = busy || !assistant;
  }
  $("question").readOnly = $("memory-input").readOnly = (busy && !!message) || !assistant;
  $("clear-chat").disabled ||= !assistant?.chat.length;
  for (const button of $("memories").querySelectorAll("button")) button.disabled = busy;
  for (const button of $("project-panel").querySelectorAll("#projects [data-action], #reminders [data-action]")) {
    button.disabled = busy || (sharing && button.dataset.action === "share");
  }
  $("schedule-save").disabled = $("schedule-title").readOnly = $("schedule-due").readOnly = busy;
  $("assistant-status").className = $("project-status").className = failed ? "error" : "";
  $("assistant-status").textContent = projectAction ? "" : message;
  $("project-status").textContent = projectAction || !assistant ? message : "";
}

async function runAssistant(action, text = "") {
  if (!session || $("pages").hidden || assistantBusy || (action && !assistant)) return;
  const request = ++assistantRevision;
  const projectAction = ["track", "pause", "update", "schedule", "dismiss"].includes(action);
  const scheduling = action === "schedule" ? activeProject : null;
  const loading = {ask: "正在分析邮件主题…", remember: "正在添加记忆…", forget: "正在删除记忆…",
    schedule: "正在添加提醒…", dismiss: "正在移除提醒…",
    clear: "正在清空对话…", track: "正在开启跟踪…", pause: "正在暂停跟踪…", update: "正在整理项目…"};
  setAssistantState(true, loading[action] || (assistant ? "" : "正在加载助手…"), false, projectAction);
  if (scheduling) $("project-dialog-status").textContent = loading.schedule;
  try {
    const result = await api("assistant", action ? {action, text} : undefined, session.session_key);
    if (request !== assistantRevision) return;
    const chatChanged = !assistant || JSON.stringify(assistant.chat) !== JSON.stringify(result.chat);
    assistant = result;
    if (action === "ask") $("question").value = "";
    if (action === "remember") $("memory-input").value = "";
    if (chatChanged) renderChat();
    renderMemories();
    renderProjects();
    if (scheduling && scheduling === activeProject) closeProject();
    setAssistantState(false, {track: "已开启自动跟踪。", pause: "已暂停自动跟踪。", update: "项目整理完成。",
      schedule: "已添加提醒。", dismiss: "已移除提醒。"}[action] || "", false, projectAction);
    if (assistant.tracking && !refreshTimer) refreshTimer = setTimeout(() => loadMail(true), 60000);
  } catch (error) {
    if (request !== assistantRevision) return;
    if (error.status === 401 || error.code === "session_changed") return restore();
    if (error.status === 403 && error.code !== "mailhub_gateway_forbidden") {
      resetAssistant();
      $("notice").textContent = reason(error);
      return;
    }
    if (scheduling && scheduling === activeProject) $("project-dialog-status").textContent = reason(error);
    setAssistantState(false, reason(error), true, projectAction);
  }
}

$("bind-add").onclick = () => openBinding();
$("bind-cancel").onclick = resetBinding;
$("bind-dialog").oncancel = resetBinding;
$("bind-form").onsubmit = event => {
  event.preventDefault();
  changeMailbox("bind", {email: $("bind-email").value.trim(), password: $("bind-code").value});
};
for (const view of ["chat", "mail", "project"]) $(view + "-tab").onclick = () => selectPage(view);
compact.onchange = () => selectPage($("content").dataset.view);
$("ask-form").onsubmit = event => {
  event.preventDefault();
  const text = $("question").value.trim();
  if (text) runAssistant("ask", text);
};
$("memory-form").onsubmit = event => {
  event.preventDefault();
  const text = $("memory-input").value.trim();
  if (text) runAssistant("remember", text);
};
$("clear-chat").onclick = () => {
  if (confirm("确定清空当前组织中的个人对话吗？已添加的记忆和项目会保留。")) runAssistant("clear");
};
$("tracking").onclick = () => runAssistant(assistant.tracking ? "pause" : "track");
$("update-projects").onclick = () => runAssistant("update");

$("auth").onsubmit = authenticate;
$("mode").onclick = () => {
  setMode(!inviting);
  $(inviting ? "invitation" : "identifier").focus();
};
$("tenant").onchange = () => changeSession($("tenant").value);
$("logout").onclick = () => changeSession();
$("retry").onclick = () => restore();
$("refresh").onclick = () => {
  $("connection-status").textContent = "";
  if ($("closed").hidden) loadMail();
  else restore();
};
$("search").oninput = () => browseMail(1, 280);
$("page-prev").onclick = () => browseMail(mailPage - 1);
$("page-next").onclick = () => browseMail(mailPage + 1);
$("clear").onclick = () => {
  $("search").value = "";
  choose("");
  $("search").focus();
};
if (channel) channel.onmessage = event => restore(event.data === "logout");
window.addEventListener("pagehide", clearSession);
window.addEventListener("pageshow", event => { if (event.persisted) restore(true); });
restore(true);
