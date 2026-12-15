import DOMPurify from "dompurify";
import { useEffect, useMemo, useRef, useState } from "react";

const RASTER_DATA = /^data:image\/(?:png|jpeg|gif|webp);base64,[a-z\d+/=\s]+$/i;

function externalImageUrl(value: string): string | null {
  try {
    const url = new URL(value.startsWith("//") ? "https:" + value : value);
    const host = url.hostname.toLowerCase();
    if (!/^https?:$/.test(url.protocol) || url.username || url.password) return null;
    // Mail must never turn relative URLs or local network addresses into image requests.
    if (!host.includes(".") || host.endsWith(".localhost") || host.endsWith(".local") || host.includes(":")) return null;
    if (/^(?:0|10|127|169\.254|192\.168|172\.(?:1[6-9]|2\d|3[01]))\./.test(host)) return null;
    return url.href;
  } catch {
    return null;
  }
}

/** The returned document is only ever mounted in a sandboxed iframe, never the app DOM. */
export function prepareEmailDocument(html: string, inlineImages: Record<string, string>, loadImages: boolean) {
  const root = DOMPurify.sanitize(html, {
    WHOLE_DOCUMENT: true,
    RETURN_DOM: true,
    USE_PROFILES: { html: true },
    FORBID_TAGS: ["script", "iframe", "frame", "frameset", "object", "embed", "base", "meta", "link", "form", "input", "button", "select", "textarea", "video", "audio", "source", "track", "template"],
    FORBID_ATTR: ["srcset", "ping", "action", "formaction", "background", "autofocus", "contenteditable", "download"],
  }) as HTMLElement;
  let externalImages = 0;
  const imageOrigins = new Set<string>();
  for (const image of root.querySelectorAll("img")) {
    const source = image.getAttribute("src")?.trim() ?? "";
    if (/^cid:/i.test(source)) {
      let cid = source.slice(4).replace(/^<|>$/g, "");
      try { cid = decodeURIComponent(cid); } catch { /* An invalid CID stays unresolved. */ }
      const data = Object.hasOwn(inlineImages, cid) ? inlineImages[cid] : "";
      if (RASTER_DATA.test(data)) image.setAttribute("src", data);
      else image.removeAttribute("src");
    } else if (!RASTER_DATA.test(source)) {
      const external = externalImageUrl(source);
      if (external) externalImages += 1;
      if (external && loadImages) {
        image.setAttribute("src", external);
        imageOrigins.add(new URL(external).origin);
      }
      else image.removeAttribute("src");
    }
    image.setAttribute("referrerpolicy", "no-referrer");
  }
  // Keep the visual content but leave original recruiting actions to the mailbox.
  for (const link of root.querySelectorAll("a, area")) {
    link.removeAttribute("href");
    link.removeAttribute("target");
  }
  const doc = root.ownerDocument;
  const head = root.querySelector("head")!;
  const policy = doc.createElement("meta");
  policy.httpEquiv = "Content-Security-Policy";
  policy.content = "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data: " + [...imageOrigins].join(" ") + "; font-src 'none'; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'";
  const referrer = doc.createElement("meta");
  referrer.name = "referrer";
  referrer.content = "no-referrer";
  const defaults = doc.createElement("style");
  defaults.textContent = "html{color-scheme:light;background:#fff}body{margin:8px;font-family:Arial,'Microsoft YaHei',sans-serif;font-size:14px;overflow-wrap:break-word}img{max-width:100%;object-fit:contain}a:not([href]){cursor:default}";
  // CSP is first, before any original CSS/resources. Original rules retain their precedence.
  head.prepend(policy, referrer, defaults);
  return { srcDoc: "<!doctype html>" + root.outerHTML, externalImages };
}

function HtmlEmail({ srcDoc }: { srcDoc: string }) {
  const frame = useRef<HTMLIFrameElement>(null);
  const observer = useRef<ResizeObserver | null>(null);
  const [height, setHeight] = useState(480);
  useEffect(() => () => observer.current?.disconnect(), []);
  const measureFrame = () => {
    observer.current?.disconnect();
    const body = frame.current?.contentDocument?.body;
    if (!body) return;
    const measure = () => setHeight(Math.min(40000, Math.max(360, body.scrollHeight + 32, body.offsetHeight + 32)));
    measure();
    if (typeof ResizeObserver !== "undefined") {
      observer.current = new ResizeObserver(measure);
      observer.current.observe(body);
    }
  };
  return <iframe ref={frame} title="邮件原始排版" className="resume-screening__email-frame" sandbox="allow-same-origin" referrerPolicy="no-referrer" srcDoc={srcDoc} style={{ height }} onLoad={measureFrame} />;
}

const NO_IMAGES: Record<string, string> = {};

export function EmailBody({ html, text, inlineImages = NO_IMAGES }: { html?: string | null; text: string; inlineImages?: Record<string, string> }) {
  const [mode, setMode] = useState<"original" | "text">("original");
  const [loadImages, setLoadImages] = useState(false);
  const prepared = useMemo(() => html ? prepareEmailDocument(html, inlineImages, loadImages) : null, [html, inlineImages, loadImages]);
  const showHtml = Boolean(html) && mode === "original";
  return (
    <section className="resume-screening__email-body" aria-labelledby="email-body-heading">
      <div className="resume-screening__email-body-toolbar">
        <h2 id="email-body-heading">邮件正文</h2>
        {html ? <div className="resume-screening__email-view-options" role="group" aria-label="正文显示方式">
          <button type="button" aria-pressed={mode === "original"} onClick={() => setMode("original")}>原始排版</button>
          <button type="button" aria-pressed={mode === "text"} onClick={() => setMode("text")}>纯文字</button>
        </div> : null}
      </div>
      {showHtml && prepared?.externalImages ? <div className="resume-screening__email-images-note">
        <span>{loadImages ? "已允许此邮件加载外部图片。" : "外部图片未加载；加载可能向发件方回报阅读。"}</span>
        <button type="button" className="resume-screening__link-button" onClick={() => setLoadImages(!loadImages)}>{loadImages ? "隐藏外部图片" : "加载外部图片"}</button>
      </div> : null}
      {showHtml && prepared ? <HtmlEmail srcDoc={prepared.srcDoc} /> : <pre>{text || "未提取到可展示的正文。请下载原始邮件查看完整内容。"}</pre>}
    </section>
  );
}
