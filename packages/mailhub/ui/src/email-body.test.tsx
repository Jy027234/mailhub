import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { EmailBody, prepareEmailDocument } from "./email-body.js";

afterEach(cleanup);
const pixel = "data:image/png;base64,iVBORw0KGgo=";
const original = `<html><head><style>.resume{color:#345678;border-collapse:collapse}</style></head><body style="background:#fafafa"><table class="resume" width="700"><tr><td>成本会计</td><td>8000 元</td></tr></table><img src="cid:photo%40resume" alt="内嵌照片"><img src="https://images.example.test/resume.png" alt="外部照片"></body></html>`;

describe("email HTML presentation", () => {
  it("preserves tables and styling, embeds CID images and blocks external images initially", () => {
    const result = prepareEmailDocument(original, { "photo@resume": pixel }, false);
    const doc = new DOMParser().parseFromString(result.srcDoc, "text/html");
    expect(doc.querySelector("table")?.getAttribute("width")).toBe("700");
    expect(doc.querySelector("td")?.textContent).toBe("成本会计");
    expect(doc.querySelector("body")?.style.background).toBe("rgb(250, 250, 250)");
    expect(doc.querySelectorAll("style")[1].textContent).toContain(".resume");
    expect(doc.querySelectorAll("img")[0].getAttribute("src")).toBe(pixel);
    expect(doc.querySelectorAll("img")[1].hasAttribute("src")).toBe(false);
    expect(result.externalImages).toBe(1);
    expect(doc.head.firstElementChild?.getAttribute("content")).toContain("default-src 'none'");
  });

  it("removes active content, navigation and local image requests even after image consent", () => {
    const result = prepareEmailDocument(original + `<script>alert(1)</script><iframe src="/workspace"></iframe><meta http-equiv="refresh" content="0;url=/workspace"><base href="https://bad.example"><link rel="stylesheet" href="https://bad.example/style"><form action="/api"><input></form><img src="http://127.0.0.1:8090/api/resume-screening/status" onerror="alert(1)"><img src="//192.168.1.1/track"><img src="/api/test"><img src="data:image/svg+xml,test"><a href="javascript:alert(1)">操作</a>`, {}, true);
    const doc = new DOMParser().parseFromString(result.srcDoc, "text/html");
    expect(doc.querySelector("script,iframe,form,input,base,link,[onerror],[href]" )).toBeNull();
    expect(doc.querySelector('meta[http-equiv="refresh"]')).toBeNull();
    const sources = Array.from(doc.querySelectorAll("img[src]"), image => image.getAttribute("src"));
    expect(sources).toEqual(["https://images.example.test/resume.png"]);
    const csp = doc.head.firstElementChild?.getAttribute("content");
    expect(csp).toContain("img-src data: https://images.example.test;");
    expect(csp).toContain("script-src 'none'");
  });

  it("defaults to original layout, supports plain text and allows explicit image loading", () => {
    render(<EmailBody html={original} text="可复制的正文" inlineImages={{ "photo@resume": pixel }} />);
    const frame = screen.getByTitle("邮件原始排版");
    expect(frame.getAttribute("sandbox")).toBe("allow-same-origin");
    expect(frame.getAttribute("srcdoc")).not.toContain('src="https://images.example.test');
    fireEvent.click(screen.getByRole("button", { name: "加载外部图片" }));
    expect(frame.getAttribute("srcdoc")).toContain('src="https://images.example.test');
    fireEvent.click(screen.getByRole("button", { name: "纯文字" }));
    expect(screen.queryByTitle("邮件原始排版")).toBeNull();
    expect(screen.getByText("可复制的正文")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "原始排版" }));
    expect(screen.getByTitle("邮件原始排版")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "隐藏外部图片" }));
    expect(screen.getByTitle("邮件原始排版").getAttribute("srcdoc")).not.toContain('src="https://images.example.test');
  });

  it("keeps plain mail and empty content readable without offering a nonexistent HTML view", () => {
    const { rerender } = render(<EmailBody text={'Plain <img src=x onerror=alert(1)>'} />);
    expect(screen.queryByRole("group", { name: "正文显示方式" })).toBeNull();
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.getByText(/Plain <img/)).toBeTruthy();
    rerender(<EmailBody text="" />);
    expect(screen.getByText(/未提取到可展示的正文/)).toBeTruthy();
  });
});
