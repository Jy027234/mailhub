/**
 * Headless accessibility gate (WCAG 2.2 AA, semantics half).
 *
 * jsdom has no layout engine, so this suite proves roles, accessible names,
 * ARIA wiring, heading order, keyboard operability and live regions.  Colour
 * contrast, target size, reflow/zoom and motion are explicitly out of scope
 * here and must be checked in a browser — see the coverage table in README.md
 * and the rendering half in `a11y.browser.test.tsx`.
 */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, describe, expect, it, vi } from "vitest";

import { fakeClient, THREADS } from "./a11y.fixtures.js";
import { MailHubWorkspace, type MailHubUiThreadPage } from "./index.js";
import { MailHubStandalone } from "./standalone.js";

// vitest runs without globals here, so Testing Library cannot register its own
// auto-cleanup; unmounting explicitly keeps each assertion on one document.
afterEach(cleanup);

async function violations(container: HTMLElement): Promise<string[]> {
  const results = await axe.run(container, {
    rules: {
      // No layout engine in jsdom: contrast and target size need a browser.
      "color-contrast": { enabled: false },
      "target-size": { enabled: false },
    },
  });
  return results.violations.map(
    (violation) =>
      `${violation.id} (${violation.impact ?? "unknown"}): ${violation.nodes
        .map((node) => node.target.join(" "))
        .join(" | ")}`,
  );
}

describe("harness liveness", () => {
  it("flags a known violation, proving the axe gate can fail", async () => {
    const { container } = render(
      <div>
        <button type="button" aria-label="" />
        <img src="unlabelled.png" />
      </div>,
    );
    const found = await violations(container);
    expect(found.some((item) => item.startsWith("button-name"))).toBe(true);
    expect(found.some((item) => item.startsWith("image-alt"))).toBe(true);
  });
});

describe("workspace semantics", () => {
  it("renders the inbox with no detectable violations", async () => {
    const { container } = render(<MailHubWorkspace client={fakeClient()} />);
    await screen.findByText("Delivery schedule");
    expect(await violations(container)).toEqual([]);
  });

  it("renders the candidate and connection views with no detectable violations", async () => {
    const { container } = render(<MailHubWorkspace client={fakeClient()} />);
    await screen.findByText("Delivery schedule");

    fireEvent.click(screen.getAllByRole("tab")[1]);
    await screen.findByText("Confirm delivery date");
    expect(await violations(container)).toEqual([]);

    fireEvent.click(screen.getAllByRole("tab")[2]);
    await screen.findByText("连接状态");
    expect(await violations(container)).toEqual([]);
  });

  it("stays accessible in the English bundle", async () => {
    const { container } = render(<MailHubWorkspace client={fakeClient()} locale="en-US" />);
    await screen.findByText("Delivery schedule");
    expect(screen.getByRole("tablist", { name: "Mail views" })).toBeTruthy();
    expect(await violations(container)).toEqual([]);
  });
});

describe("keyboard and ARIA wiring", () => {
  it("implements a tab widget with roving tabindex and arrow-key navigation", async () => {
    render(<MailHubWorkspace client={fakeClient()} />);
    await screen.findByText("Delivery schedule");

    let tabs = screen.getAllByRole("tab");
    expect(tabs).toHaveLength(3);
    expect(tabs.map((tab) => tab.getAttribute("tabindex"))).toEqual(["0", "-1", "-1"]);
    expect(tabs.every((tab) => tab.getAttribute("aria-controls") === "mailhub-view-panel")).toBe(true);
    expect(screen.getByRole("tabpanel").getAttribute("aria-labelledby")).toBe(tabs[0].id);

    tabs[0].focus();
    fireEvent.keyDown(tabs[0], { key: "ArrowRight" });
    await waitFor(() => {
      tabs = screen.getAllByRole("tab");
      expect(tabs[1].getAttribute("aria-selected")).toBe("true");
    });
    expect(document.activeElement).toBe(tabs[1]);
    expect(screen.getByRole("tabpanel").getAttribute("aria-labelledby")).toBe(tabs[1].id);

    fireEvent.keyDown(tabs[1], { key: "End" });
    await waitFor(() => {
      expect(screen.getAllByRole("tab")[2].getAttribute("aria-selected")).toBe("true");
    });

    fireEvent.keyDown(screen.getAllByRole("tab")[2], { key: "Home" });
    await waitFor(() => {
      expect(screen.getAllByRole("tab")[0].getAttribute("aria-selected")).toBe("true");
    });
  });

  it("exposes inbox filters as toggle buttons, not tabs", async () => {
    render(<MailHubWorkspace client={fakeClient()} />);
    await screen.findByText("Delivery schedule");

    const filters = screen.getByRole("group", { name: "邮件筛选" });
    const buttons = within(filters).getAllByRole("button");
    expect(buttons).toHaveLength(6);
    expect(buttons[0].getAttribute("aria-pressed")).toBe("true");
    expect(buttons[1].getAttribute("aria-pressed")).toBe("false");
    expect(within(filters).queryAllByRole("tab")).toHaveLength(0);

    fireEvent.click(buttons[1]);
    await waitFor(() => {
      expect(within(filters).getAllByRole("button")[1].getAttribute("aria-pressed")).toBe("true");
    });
  });

  it("names the search field and announces the empty state", async () => {
    const { container } = render(
      <MailHubWorkspace client={fakeClient({ listThreads: async () => [] })} />,
    );
    const empty = await screen.findByRole("status");
    expect(screen.getByRole("textbox", { name: "搜索邮件" })).toBeTruthy();
    expect(empty.textContent).toBe("暂无线程。");
    expect(container.querySelector("[aria-busy]")).toBeTruthy();
  });

  it("announces a host failure instead of silently showing stale data", async () => {
    render(
      <MailHubWorkspace
        client={fakeClient({
          listConnections: async () => {
            throw new Error("host failure");
          },
        })}
      />,
    );
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe("MailHub 请求未完成；宿主未将失败当作成功。");
  });
});

describe("embedding outline", () => {
  it("keeps a single top-level heading in the standalone shell", async () => {
    const { container } = render(<MailHubStandalone client={fakeClient()} />);
    await screen.findByText("Delivery schedule");
    expect(container.querySelectorAll("h1")).toHaveLength(1);
    expect(container.querySelector("h1")?.textContent).toBe("MailHub");
    expect(container.querySelector("h2")?.textContent).toBe("统一收件箱");
    expect(await violations(container)).toEqual([]);
  });

  it("lets the host choose the workspace heading level", async () => {
    const { container } = render(
      <MailHubWorkspace client={fakeClient()} headingLevel={2} locale="en-US" />,
    );
    await screen.findByText("Delivery schedule");
    expect(container.querySelectorAll("h1")).toHaveLength(0);
    expect(container.querySelector("h2")?.textContent).toBe("Unified inbox");
  });
});

describe("workspace actions", () => {
  it("passes the selected account to the host and ignores an older account response", async () => {
    let resolveFirst: ((page: MailHubUiThreadPage) => void) | undefined;
    const second = { ...THREADS[0], thread_id: "thread-2", connection_id: "connection-2", normalized_subject: "Second account" };
    const client = fakeClient({
      listConnections: async () => [
        { connection_id: "connection-1", provider: "imap_smtp", email_address: "first@example.test", status: "active", revision: 1 },
        { connection_id: "connection-2", provider: "imap_smtp", email_address: "second@example.test", status: "active", revision: 1 },
      ],
      listThreadPage: async (options) => options?.connectionId === "connection-1"
        ? new Promise<MailHubUiThreadPage>((resolve) => { resolveFirst = resolve; })
        : { data: options?.connectionId === "connection-2" ? [second] : THREADS, next_cursor: options?.connectionId ? null : "old-cursor", has_more: !options?.connectionId },
    });
    render(<MailHubWorkspace client={client} />);
    await screen.findByText("Delivery schedule");
    expect(screen.getByRole("button", { name: "加载更多" })).toBeTruthy();
    fireEvent.change(screen.getByRole("combobox", { name: "邮箱账号" }), { target: { value: "connection-1" } });
    expect(resolveFirst).toBeDefined();
    expect(screen.queryByText("Delivery schedule")).toBeNull();
    expect(screen.queryByRole("button", { name: "加载更多" })).toBeNull();
    fireEvent.change(screen.getByRole("combobox", { name: "邮箱账号" }), { target: { value: "connection-2" } });
    await screen.findByText("Second account");
    await act(async () => resolveFirst?.({ data: THREADS, next_cursor: null, has_more: false }));
    expect(screen.queryByText("Delivery schedule")).toBeNull();
    expect(screen.getByText("Second account")).toBeTruthy();
  });

  it("removes the previous page and cursor while a new search is pending", async () => {
    let resolveSearch: ((threads: typeof THREADS) => void) | undefined;
    const client = fakeClient({
      listThreadPage: async () => ({ data: THREADS, next_cursor: "old-cursor", has_more: true }),
      listThreads: async () => new Promise<typeof THREADS>((resolve) => { resolveSearch = resolve; }),
    });
    render(<MailHubWorkspace client={client} />);
    await screen.findByText("Delivery schedule");
    expect(screen.getByRole("button", { name: "加载更多" })).toBeTruthy();
    fireEvent.change(screen.getByRole("textbox", { name: "搜索邮件" }), { target: { value: "updated" } });
    fireEvent.click(screen.getByRole("button", { name: "搜索" }));
    expect(resolveSearch).toBeDefined();
    expect(screen.queryByText("Delivery schedule")).toBeNull();
    expect(screen.queryByRole("button", { name: "加载更多" })).toBeNull();
    await act(async () => resolveSearch?.([{ ...THREADS[0], thread_id: "search-1", normalized_subject: "Updated result" }]));
    expect(screen.getByText("Updated result")).toBeTruthy();
  });

  it("saves a draft but requires a host confirmation flow before sending", async () => {
    const sendDraft = vi.fn();
    const createDraft = vi.fn(async () => ({
      draft_id: "draft-1", revision: 2, status: "draft", subject: "Test subject",
      recipient_addresses: ["buyer@example.test"], cc_addresses: [], bcc_addresses: [],
      content_sha256: "a".repeat(64), recipient_digest: "b".repeat(64),
    }));
    const { container } = render(<MailHubWorkspace client={fakeClient({ createDraft, sendDraft })} />);
    await screen.findByText("Delivery schedule");
    fireEvent.click(screen.getByRole("button", { name: "新建草稿" }));
    fireEvent.change(screen.getByRole("textbox", { name: "收件人" }), { target: { value: "buyer@example.test" } });
    fireEvent.change(screen.getByRole("textbox", { name: "主题" }), { target: { value: "Test subject" } });
    fireEvent.change(screen.getByRole("textbox", { name: "正文" }), { target: { value: "Body" } });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("草稿已保存，请核对发送摘要。");
    expect(createDraft).toHaveBeenCalledWith(expect.objectContaining({ connectionId: "connection-1", to: ["buyer@example.test"], subject: "Test subject" }));
    expect(screen.getByText("宿主尚未提供发送确认流程；可保存草稿，暂不能提交发送。")).toBeTruthy();
    expect((screen.getByRole("button", { name: "确认并提交发送" }) as HTMLButtonElement).disabled).toBe(true);
    expect(sendDraft).not.toHaveBeenCalled();
    expect(await violations(container)).toEqual([]);
  });

  it("invalidates a saved draft on edits and sends only its saved revision after host confirmation", async () => {
    const sendDraft = vi.fn(async () => ({}));
    const confirmDraftSend = vi.fn(async () => ({ confirmationRef: "host-confirmed-ref" }));
    const createDraft = vi.fn(async (input: { subject: string }) => ({
      draft_id: input.subject === "Updated subject" ? "draft-2" : "draft-1", revision: 3, status: "draft", subject: input.subject,
      recipient_addresses: ["buyer@example.test"], cc_addresses: [], bcc_addresses: [],
      content_sha256: "a".repeat(64), recipient_digest: "b".repeat(64),
    }));
    render(<MailHubWorkspace client={fakeClient({ createDraft, confirmDraftSend, sendDraft })} />);
    await screen.findByText("Delivery schedule");
    fireEvent.click(screen.getByRole("button", { name: "新建草稿" }));
    fireEvent.change(screen.getByRole("textbox", { name: "收件人" }), { target: { value: "buyer@example.test" } });
    fireEvent.change(screen.getByRole("textbox", { name: "主题" }), { target: { value: "Test subject" } });
    fireEvent.change(screen.getByRole("textbox", { name: "正文" }), { target: { value: "Body" } });
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("草稿已保存，请核对发送摘要。");
    fireEvent.change(screen.getByRole("textbox", { name: "主题" }), { target: { value: "Updated subject" } });
    expect(screen.queryByRole("button", { name: "确认并提交发送" })).toBeNull();
    expect(sendDraft).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "保存草稿" }));
    await screen.findByText("草稿已保存，请核对发送摘要。");
    fireEvent.click(screen.getByRole("button", { name: "确认并提交发送" }));
    await screen.findByText("发送请求已提交；实际投递结果请查看操作状态。");
    expect(confirmDraftSend).toHaveBeenCalledWith(expect.objectContaining({ draft_id: "draft-2", revision: 3 }));
    expect(sendDraft).toHaveBeenCalledWith({ draftId: "draft-2", expectedRevision: 3, contentSha256: "a".repeat(64), recipientDigest: "b".repeat(64), confirmationRef: "host-confirmed-ref" });
  });

  it("keeps the latest filter results when an older request finishes later", async () => {
    let resolveUnread: ((page: MailHubUiThreadPage) => void) | undefined;
    const client = fakeClient({
      listThreadPage: async (options) => options?.unread
        ? new Promise<MailHubUiThreadPage>((resolve) => { resolveUnread = resolve; })
        : { data: THREADS, next_cursor: null, has_more: false },
    });
    const { container } = render(<MailHubWorkspace client={client} />);
    await screen.findByText("Delivery schedule");
    const filters = screen.getByRole("group", { name: "邮件筛选" });
    fireEvent.click(within(filters).getByRole("button", { name: "未读" }));
    expect(resolveUnread).toBeDefined();
    fireEvent.click(within(filters).getByRole("button", { name: "全部" }));
    await waitFor(() => expect(within(filters).getByRole("button", { name: "全部" }).getAttribute("aria-pressed")).toBe("true"));
    await act(async () => { await Promise.resolve(); });
    expect(container.querySelector(".mailhub-workspace")?.getAttribute("aria-busy")).toBe("true");
    await act(async () => resolveUnread?.({ data: [], next_cursor: null, has_more: false }));
    expect(screen.getByText("Delivery schedule")).toBeTruthy();
    expect(container.querySelector(".mailhub-workspace")?.getAttribute("aria-busy")).toBe("false");
  });

  it("shows a fetched body only under its own message", async () => {
    const client = fakeClient({
      getThread: async () => ({
        thread: {
          thread_id: "thread-1", connection_id: "connection-1", normalized_subject: "Delivery schedule",
          participant_addresses: ["buyer@example.test"], latest_at: "2026-08-19T08:00:00Z",
          message_count: 2, revision: 1,
        },
        messages: [
          { message_id: "message-1", thread_id: "thread-1", sender_address: "first@example.test", recipient_addresses: [], subject: "First", received_at: "2026-08-19T08:00:00Z" },
          { message_id: "message-2", thread_id: "thread-1", sender_address: "second@example.test", recipient_addresses: [], subject: "Second", received_at: "2026-08-19T09:00:00Z" },
        ],
        content_policy: "metadata_only",
      }),
      getMessageContent: async (id) => `Body for ${id}`,
    });
    const { container } = render(<MailHubWorkspace client={client} />);
    fireEvent.click(await screen.findByRole("button", { name: /Delivery schedule/ }));
    fireEvent.click(await screen.findByRole("button", { name: /first@example.test/ }));
    await screen.findByText("Body for message-1");
    const bodies = Array.from(container.querySelectorAll(".mailhub-workspace__message pre"));
    expect(bodies.map((body) => body.textContent)).toEqual(["Body for message-1", "正文按需读取。"]);

    fireEvent.click(screen.getByRole("button", { name: /second@example.test/ }));
    await screen.findByText("Body for message-2");
    expect(bodies.map((body) => body.textContent)).toEqual(["正文按需读取。", "Body for message-2"]);
  });

  it("reports candidate review and connection sync failures", async () => {
    const onError = vi.fn();
    const client = fakeClient({
      reviewCandidate: async () => { throw new Error("review failed"); },
      enqueueSync: async () => { throw new Error("sync failed"); },
    });
    render(<MailHubWorkspace client={client} onError={onError} />);
    await screen.findByText("Delivery schedule");

    fireEvent.click(screen.getAllByRole("tab")[1]);
    fireEvent.click(await screen.findByRole("button", { name: "批准" }));
    await waitFor(() => expect(onError).toHaveBeenCalledWith(expect.objectContaining({ message: "review failed" })));
    expect(screen.getByRole("alert")).toBeTruthy();

    fireEvent.click(screen.getAllByRole("tab")[2]);
    fireEvent.click(screen.getByRole("button", { name: "增量同步" }));
    await waitFor(() => expect(onError).toHaveBeenCalledWith(expect.objectContaining({ message: "sync failed" })));
  });
});
