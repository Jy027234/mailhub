import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { OutboxPanel } from "./outbox-panel.js";
import type { OutboxRecord, ResumeScreeningClient, ResumeScreeningFullMessage, WorkspaceRequest } from "./resume-screening.js";

afterEach(cleanup);

const draft: OutboxRecord = {
  id: "a/1", revision: 1, kind: "compose", status: "draft",
  sender: "sender@example.test", to: ["to@example.test"], subject: "沟通", body_text: "正文内容",
  created_at: "2026-10-01T08:00:00Z", updated_at: "2026-10-01T08:00:00Z",
  source_job_id: null, source_result_ids: [], error_code: null,
  items: [{ id: "one", subject: "沟通", status: "pending", source_result_id: null, message_id: null, error_code: null, sent_copy_status: "pending" }],
};

function makeProps(record: OutboxRecord, workspace?: WorkspaceRequest) {
  let saved = record;
  return {
    record, records: [record], loading: false, error: "",
    client: {
      workspace,
      getOutbox: vi.fn(async () => saved),
      updateOutbox: vi.fn(async (_id: string, input: Parameters<ResumeScreeningClient["updateOutbox"]>[1]) => {
        const attachments = input.attachments?.map((entry, index) => "id" in entry ?
          saved.attachments!.find(file => file.id === entry.id)! :
          { id: `saved-${index}`, name: entry.name, size: atob(entry.data_base64).length }) ?? saved.attachments;
        saved = { ...saved, ...input, attachments, revision: saved.revision + 1 };
        return saved;
      }),
      sendOutbox: vi.fn(async () => ({ ...saved, status: "sending" as const })),
    },
    onRecordChange: vi.fn(), onSelect: vi.fn(), onRefreshList: async () => {},
    onOpenMessage: vi.fn(), onUnauthorized: vi.fn(),
  };
}

describe("outbox draft review", () => {
  it.each([["draft", "WorkBuddy 草稿"], ["request_send", "WorkBuddy 申请发送"]])("reviews WorkBuddy %s before sending", async (workbuddy_request, label) => {
    const record = { ...draft, requires_review: true, workbuddy_request };
    const props = makeProps(record);
    render(<OutboxPanel {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "邮件记录" }));
    expect(within(screen.getByRole("navigation")).getByText(label)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));
    expect(props.client.sendOutbox).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "确认发送" }));
    expect(props.client.sendOutbox).toHaveBeenCalledWith(draft.id, { revision: 1 });
  });

  it.each(["compose", "reply"] as const)("keeps local files in the %s draft until saved, then reviews exactly that revision", async kind => {
    const props = makeProps({ ...draft, kind, attachments: [{ id: "kept", name: "原有.pdf", size: 4 }] });
    const guard = vi.fn();
    function Editor() {
      const [record, setRecord] = useState(props.record);
      return <OutboxPanel {...props} record={record} onGuardChange={guard} onRecordChange={setRecord} />;
    }
    render(<Editor />);
    fireEvent.change(screen.getByLabelText("选择本地附件"), { target: { files: [
      new File(["abc"], "合同.txt"), new File(["xyz"], "移除.pdf"),
    ] } });
    expect(guard).toHaveBeenLastCalledWith("dirty");
    fireEvent.click(screen.getByRole("button", { name: "移除附件 移除.pdf" }));
    expect(props.client.updateOutbox).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));
    const review = within(await screen.findByRole("region", { name: "发送前核对" }));
    expect(review.getByText(/第 2 版/)).toBeTruthy();
    expect(review.getByText("合同.txt")).toBeTruthy();
    expect(review.getByText("原有.pdf")).toBeTruthy();
    expect(review.queryByText("移除.pdf")).toBeNull();
    expect(props.client.updateOutbox).toHaveBeenCalledWith(draft.id, expect.objectContaining({
      attachments: [{ id: "kept" }, { name: "合同.txt", data_base64: "YWJj" }],
    }));
    expect(props.client.sendOutbox).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "移除附件 原有.pdf" }));
    expect(screen.queryByRole("button", { name: "确认发送" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));
    fireEvent.click(await screen.findByRole("button", { name: "确认发送" }));
    await waitFor(() => expect(props.client.sendOutbox).toHaveBeenCalledWith(draft.id, { revision: 3 }));
  });

  it("rejects oversized local selections before reading and does not add uploads to forwarded mail", () => {
    const props = makeProps(draft);
    const { rerender } = render(<OutboxPanel {...props} />);
    const picker = screen.getByLabelText("选择本地附件");
    fireEvent.change(picker, { target: { files: [{ name: "big", size: 11 * 1024 ** 2 }] } });
    expect(screen.getByRole("alert").textContent).toContain("超过 10 MiB");
    fireEvent.change(picker, { target: { files: Array(2).fill({ name: "big", size: 9 * 1024 ** 2 }) } });
    expect(screen.getByRole("alert").textContent).toContain("合计不能超过 16 MiB");
    expect(props.client.updateOutbox).not.toHaveBeenCalled();
    rerender(<OutboxPanel {...props} record={{ ...draft, id: "forward", kind: "forward" }} />);
    expect(screen.queryByLabelText("选择本地附件")).toBeNull();
  });

  it("preserves dirty text and files across a newer revision until explicit discard and reload", async () => {
    const props = makeProps(draft);
    const { rerender } = render(<OutboxPanel {...props} />);
    fireEvent.change(screen.getByLabelText("正文"), { target: { value: "未保存" } });
    fireEvent.change(screen.getByLabelText("选择本地附件"), { target: { files: [new File(["a"], "local.txt")] } });
    const next = { ...draft, revision: 2, body_text: "其他窗口" };
    rerender(<OutboxPanel {...props} record={next} />);
    expect(screen.getByDisplayValue("未保存")).toBeTruthy();
    expect(screen.getByText("local.txt")).toBeTruthy();
    expect(screen.getByRole("button", { name: "发送邮件" }).hasAttribute("disabled")).toBe(true);
    props.client.getOutbox.mockResolvedValue(next);
    fireEvent.click(screen.getByRole("button", { name: "放弃修改并载入最新版本" }));
    await screen.findByDisplayValue("其他窗口");
    expect(screen.queryByText("local.txt")).toBeNull();
    expect(props.client.updateOutbox).not.toHaveBeenCalled();
  });
  it("offers copy reconciliation without another delivery confirmation", async () => {
    const props = makeProps({ ...draft, status: "sent", requires_review: true,
      attachments: [{ id: "kept", name: "receipts.pdf", size: 100 }],
      items: draft.items.map(item => ({ ...item, status: "sent", sent_copy_status: "unknown" })) });
    render(<OutboxPanel {...props} />);
    expect(screen.getByText("receipts.pdf")).toBeTruthy();
    expect(screen.queryByLabelText("选择本地附件")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "核对并补存副本" }));
    await waitFor(() => expect(props.client.sendOutbox).toHaveBeenCalledWith(draft.id, { revision: draft.revision }));
    expect(props.client.updateOutbox).not.toHaveBeenCalled();
    expect(screen.queryByText("确认发送")).toBeNull();
  });
  it.each(["compose", "reply", "forward"] as const)("saves copy roles then requires confirmation of each edited %s revision", async (kind) => {
    const props = makeProps({ ...draft, kind });
    function Editor() {
      const [record, setRecord] = useState(props.record);
      return <OutboxPanel {...props} record={record} onRecordChange={setRecord} />;
    }
    render(<Editor />);
    fireEvent.change(screen.getByLabelText("抄送"), { target: { value: "one@example.test，two@example.test" } });
    fireEvent.change(screen.getByLabelText("密送"), { target: { value: "blind@example.test" } });
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));
    const summary = within(await screen.findByRole("region", { name: "发送前核对" }));
    expect(summary.getByText("one@example.test、two@example.test")).toBeTruthy();
    expect(summary.getByText("blind@example.test")).toBeTruthy();
    expect(props.client.updateOutbox).toHaveBeenCalledWith(draft.id, expect.objectContaining({
      cc: ["one@example.test", "two@example.test"], bcc: ["blind@example.test"], revision: 1,
    }));
    expect(props.client.sendOutbox).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("密送"), { target: { value: "" } });
    expect(screen.queryByRole("button", { name: "确认发送" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "发送邮件" }));
    const confirm = await screen.findByRole("button", { name: "确认发送" });
    expect(screen.getByText("one@example.test、two@example.test")).toBeTruthy();
    expect(screen.queryByText("blind@example.test")).toBeNull();
    expect(props.client.updateOutbox).toHaveBeenLastCalledWith(draft.id, expect.objectContaining({ bcc: [], revision: 2 }));
    expect(props.client.sendOutbox).not.toHaveBeenCalled();
    fireEvent.click(confirm);
    await waitFor(() => expect(props.client.sendOutbox).toHaveBeenCalledWith(draft.id, { revision: 3 }));
  });

  it("opens the local source on demand and isolates it from other drafts", async () => {
    const source: ResumeScreeningFullMessage = {
      subject: "原件标题", sender: "person@example.test", to: draft.sender, date: "",
      body_text: "原件正文", body_html: '<img src="https://example.test/tracker">',
      attachments: [{ name: "合同.pdf", mime: "application/pdf", status: "ok", text: "附件" }],
      issues: [], truncated: false,
    };
    const workspace = vi.fn(async () => source);
    const props = makeProps({ ...draft, kind: "reply", has_source: true }, workspace as WorkspaceRequest);
    const { rerender } = render(<OutboxPanel {...props} />);
    expect(workspace).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "查看原邮件与附件" }));
    expect(await screen.findByText("原件正文")).toBeTruthy();
    expect(screen.getByText("合同.pdf")).toBeTruthy();
    expect(screen.queryByRole("img")).toBeNull();
    expect(workspace).toHaveBeenCalledWith("/outbox/a%2F1/source");
    rerender(<OutboxPanel {...props} record={{ ...props.record, id: "new" }} />);
    expect(screen.queryByText("原件正文")).toBeNull();
    expect(screen.queryByText("合同.pdf")).toBeNull();
    expect(props.client.sendOutbox).not.toHaveBeenCalled();
  });
});
