import { afterEach, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { AssistantAnswer } from "./assistant-answer.js";

afterEach(cleanup);

it("renders a safe analysis table with sparse mail numbers and strips historical SDK receipts", () => {
  const id = "fdread_" + "7b".repeat(32);
  const text = [
    "## 项目分析 [" + id + "]",
    "|环节|依据|", "|:---|---:|",
    "|**审核**|测试\\|样本 [2、8] [1] <img src=x onerror=bad()>|",
    "1、核实【8】及 " + id,
    "2. 确认 **证据 [2, 8]**",
  ].join("\n");
  const sources = [8, 2].map(number => ({origin: "mailbox", number, id: String(number), subject: "邮件" + number}));
  const opened: string[] = [];
  const props = {text, sources, openSource: (source: {id: string}) => opened.push(source.id)};
  const {container, rerender} = render(<AssistantAnswer {...props} />);
  expect(container.innerHTML).not.toContain(id);
  expect(screen.getByRole("heading", {name: "项目分析"})).toBeTruthy();
  expect(screen.getAllByRole("columnheader")).toHaveLength(2);
  expect(screen.getByRole("table").textContent).toContain("测试|样本");
  expect(screen.getByText("审核").tagName).toBe("STRONG");
  expect(container.querySelector("img")).toBeNull();
  expect(screen.getByRole("table").textContent).toContain("[1]");
  for (const button of screen.getAllByRole("button")) fireEvent.click(button);
  expect(opened).toEqual(["2", "8", "8", "2", "8"]);
  rerender(<AssistantAnswer {...props} busy />);
  fireEvent.click(screen.getAllByRole("button")[0]);
  expect(opened).toHaveLength(5);
  rerender(<AssistantAnswer {...props} sources={[...sources, ...sources]} />);
  expect(screen.queryByRole("button")).toBeNull();
});

it("breaks up a historical Chinese answer and keeps scope and mail numbers verifiable", () => {
  const scope = "已核对本机项目归档中的 12/19 封邮件节选，未覆盖全部邮箱。";
  const note = "（邮件5，收件，主题“RE: Follow-up / Resent — Demo Project Alpha — External Quality Review”）";
  const pair = "（邮件1、4，收件，主题分别为“Re: 回复：授权。待审”和“Re: RE: Sample Authorization”）";
  const intro = "这封授权函是申请组织用于授权顾问参与项目的合规文件。";
  const body = "审核组在 2026-12-14 的收件邮件中明确：由申请组织的 Project Manager 签署授权函";
  const { container } = render(<AssistantAnswer text={scope + "\n" + intro + body + note + "。不能据此确认发送状态" + pair + "。"} />);
  const paragraphs = container.querySelectorAll("p");
  expect(paragraphs).toHaveLength(3);
  expect(paragraphs[0].textContent).toBe(intro);
  expect(paragraphs[1].textContent).toContain(body);
  const first = screen.getByRole("button", { name: "邮件 5 的引用信息" });
  const second = screen.getByRole("button", { name: "邮件 1、4 的引用信息" });
  expect(first.textContent).toBe("[5]");
  expect(screen.getByText(note).hidden).toBe(true);
  fireEvent.click(first);
  expect(first.getAttribute("aria-expanded")).toBe("true");
  expect(screen.getByText(note).hidden).toBe(false);
  expect(screen.getByText(pair).hidden).toBe(true);
  fireEvent.click(second);
  expect(screen.getByText(pair).hidden).toBe(false);
  fireEvent.click(first);
  expect(screen.getByText(note).hidden).toBe(true);
  const disclosure = container.querySelector("details")!;
  expect(disclosure.open).toBe(false);
  fireEvent.click(screen.getByText(/已核对 12\/19 封邮件节选 · 未覆盖全部邮箱/));
  expect(disclosure.open).toBe(true);
  expect(disclosure.textContent).toContain(scope);
});

it("renders explicit conclusions, headings, lists and caveats without renumbering", () => {
  const text = [
    "**结论：** 由甲方直接提交。",
    "## 分工",
    "- **谁来签** 由申请方签署。",
    "- **谁来交** 向审核组提交。",
    "3. 核对 1.25 万元",
    "05) 复核 Part-145",
    "> **待核实**：是否已签署并发出。",
  ].join("\r\n");
  const { container } = render(<AssistantAnswer text={text} />);
  expect(container.querySelector(".assistant-answer__lead")?.textContent).toBe("结论： 由甲方直接提交。");
  expect(screen.getByRole("heading", { name: "分工" })).toBeTruthy();
  expect(screen.getAllByRole("list")).toHaveLength(2);
  expect(screen.getAllByRole("listitem")).toHaveLength(4);
  expect(screen.getByText("谁来签").tagName).toBe("STRONG");
  expect(screen.getByText("3.")).toBeTruthy();
  expect(screen.getByText("05)")).toBeTruthy();
  expect(container.querySelector(".assistant-answer__check")?.textContent).toBe("待核实：是否已签署并发出。");
});

it("keeps ambiguous references, ordinary numbers, English and untrusted markup as text", () => {
  const text = '1.25 million for Demo Kit-145 v2.0 [3] <img src=x onerror="bad()"> (Doc. 2). ' +
    '（邮件3，未签署，主题“Re: Authorization”）<a href="javascript:bad()">Link</a>';
  const { container } = render(<AssistantAnswer text={text} />);
  expect(container.querySelector("p")?.textContent).toBe(text);
  expect(container.querySelector("img, a, button, details, li, strong")).toBeNull();
});

it("distinguishes the unresolved status from supporting detail in a long archived answer", () => {
  const detail = "模板中保留申请组织对提交信息准确性的责任。";
  const context = "往来邮件中有授权函的抄送记录和签署模板，另外还有负责人的签字说明与之前的沟通记录，";
  const check = "这些记录只涉及收件，不能据此确认授权函最终是否发出。";
  const text = "已核对本机项目归档中的 12/19 封邮件节选，未覆盖全部邮箱。\n这是顾问参与申请需要的授权文件。申请组织的责任经理签署。申请与支持文件由申请组织直接递交。" + detail + context + "但" + check;
  const {container} = render(<AssistantAnswer text={text}/>);
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
  expect(container.querySelector(".assistant-answer__check")?.textContent).toContain(check);
  expect(container.querySelector(".assistant-answer__check")?.textContent).not.toContain("抄送记录");
  fireEvent.click(screen.getByText("查看详细依据"));
  expect(screen.getByText(/有授权函的抄送记录/)).toBeTruthy();
  expect(screen.getByText(detail).closest("details")?.open).toBe(true);
});
