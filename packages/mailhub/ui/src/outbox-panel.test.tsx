import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { OutboxPanel } from "./outbox-panel.js";
import type { OutboxRecord, ResumeScreeningFullMessage, WorkspaceRequest } from "./resume-screening.js";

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
      updateOutbox: vi.fn(async (_id: string, input: Partial<OutboxRecord>) => {
        saved = { ...saved, ...input, revision: saved.revision + 1 };
        return saved;
      }),
      sendOutbox: vi.fn(async () => ({ ...saved, status: "sending" as const })),
    },
    onRecordChange: vi.fn(), onSelect: vi.fn(), onRefreshList: async () => {},
    onOpenMessage: vi.fn(), onUnauthorized: vi.fn(),
  };
}

describe("outbox draft review", () => {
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
