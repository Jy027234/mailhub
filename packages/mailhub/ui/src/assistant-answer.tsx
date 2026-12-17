import { useId, useState, type ReactNode } from "react";
import { WarningIcon } from "@phosphor-icons/react/dist/csr/Warning";
import "./assistant-answer.css";

// Only fold the host's standard scope line and explicitly quoted mail subjects.
// Leave free-form evidence, including any qualifications, in the answer.
const coverage = /^已核对本机项目归档中的\s*(\d+\s*\/\s*\d+)\s*封邮件节选，未覆盖全部邮箱。/;
const citation = /[（(]邮件\s*(\d+(?:\s*[、,，]\s*\d+)*)\s*[,，]\s*(?:(?:收件|发件|抄送|已发送)\s*[,，]\s*)?主题(?:分别)?(?:为|[：:])?\s*(?:“[^”]+”|"[^"]+")(?:\s*[和及、]\s*(?:“[^”]+”|"[^"]+"))*\s*[）)]/g;
const listItem = /^([-*+•]|\d{1,3}[.)、）])(?:\s+|(?<=[、）.)•])(?=[\u3400-\u9fff*]))(.+)$/;

export type MailSource = { origin: string; id: string; subject: string; number?: number };
type AnswerProps = {
  text: string;
  sources?: MailSource[];
  openSource?: (source: MailSource) => void;
  busy?: boolean;
};

// Old threads can contain SDK receipt IDs. They are not mail numbers and
// cannot be resolved into links, even when this message also has sources.
export function cleanAnswer(text: string) {
  return text.replace(/[\[【（(]\s*(?:(?:ledger_)?fd[a-z]+_[a-f0-9]{10,}[\s,，、]*)+[\]】）)]|(?:ledger_)?fd[a-z]+_[a-f0-9]{10,}/gi, "");
}

function MailNote({ numbers, original }: { numbers: string; original: string }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  return <>
    <button type="button" className="assistant-answer__reference" aria-expanded={open}
      aria-label={"邮件 " + numbers + " 的引用信息"} aria-controls={id} onClick={() => setOpen(!open)}>
      [{numbers}]
    </button>
    <span id={id} hidden={!open} className="assistant-answer__note">{original}</span>
  </>;
}

function createInline({sources, openSource, busy}: AnswerProps) {
  const byNumber = new Map<number, MailSource | null>();
  sources?.forEach((source, index) => {
    const number = source.number ?? index + 1;
    byNumber.set(number, byNumber.has(number) ? null : source);
  });
  function references(text: string) {
    if (!openSource || !byNumber.size) return text;
    return text.split(/(\[(?:邮件|原件)?\s*\d+(?:\s*[,，、]\s*\d+)*\s*\]|【(?:邮件|原件)?\s*\d+(?:\s*[,，、]\s*\d+)*\s*】)/g)
      .map((token, index) => {
        if (!(index % 2)) return token;
        const numbers = token.match(/\d+/g)!;
        return numbers.map((raw, i) => {
          const number = Number(raw);
          const source = number > 0 && Number.isSafeInteger(number) && byNumber.get(number);
          const label = numbers.length === 1 ? token : "[" + raw + "]";
          if (!source) return label;
          const title = "查看原件 " + number + " · " + cleanAnswer(source.subject);
          return <button key={i} type="button" className="assistant-answer__reference assistant-answer__source"
            title={title} aria-label={title} disabled={busy} onClick={() => openSource(source)}>{label}</button>;
        });
      });
  }
  function emphasis(text: string) {
    return text.split(/(\*\*[^*]+\*\*)/g).map((part, index) =>
      index % 2 ? <strong key={index}>{references(part.slice(2, -2))}</strong> : references(part));
  }
  return (text: string) => {
    const result: ReactNode[] = [];
    let offset = 0;
    for (const match of text.matchAll(citation)) {
      result.push(emphasis(text.slice(offset, match.index)),
        <MailNote key={match.index} numbers={match[1]} original={match[0]} />);
      offset = match.index + match[0].length;
    }
    result.push(emphasis(text.slice(offset)));
    return result;
  };
}

function tableCells(line: string) {
  return line.replace(/^\||(?<!\\)\|$/g, "").split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, "|"));
}

// Historical answers often have no line breaks. Break on Chinese sentence
// boundaries only, keeping quoted subjects, decimal points and dates intact.
function paragraphs(line: string, archive: boolean) {
  if (!archive && line.length < 90) return [line];
  const parts: string[] = [];
  let start = 0;
  for (const mark of line.matchAll(/“[^“”]*”|"[^"]*"|\*\*[^*]+\*\*|[。！？；]/g)) {
    if (mark[0].length > 1 || (mark[0] === "；" && mark.index - start < 40)) continue;
    parts.push(line.slice(start, mark.index + 1).trim());
    start = mark.index + 1;
  }
  if (start < line.length) parts.push(line.slice(start).trim());
  return parts;
}

// For older project replies keep the opening facts visible and make the
// evidence expandable. Never infer a qualification from a quoted subject.
function archivedAnswer(parts: string[], inline: ReturnType<typeof createInline>) {
  const [lead, ...body] = parts;
  let last = body.at(-1)!;
  const unconfirmed = /(?:不能据此确认|尚不能确认|尚无法确认|目前无法确认|仍无法确认|尚未核实)/.test(
    last.replace(/“[^”]*”|"[^"]*"/g, ""));
  if (unconfirmed) {
    body.pop();
    // Keep the supporting clause available without burying the uncertainty.
    const contrast = last.match(/^(.{38,}，)但([^但]+?(?:不能据此确认|尚不能确认|尚无法确认|目前无法确认|仍无法确认|尚未核实).*)$/);
    if (contrast && !/[“"][^”"]*$/.test(contrast[1])) {
      body.push(contrast[1].slice(0, -1) + "。");
      last = contrast[2];
    }
  }
  const details = body.slice(2);
  return <>
    <p className="assistant-answer__lead">{inline(lead)}</p>
    <ul>{body.slice(0, 2).map((part, i) => <li key={i}><span>{inline(part)}</span></li>)}</ul>
    {details.length > 0 && <details className="assistant-answer__detail">
      <summary>查看详细依据</summary>
      {details.map((part, i) => <p key={i}>{inline(part)}</p>)}
    </details>}
    {unconfirmed && <div className="assistant-answer__check">
      <WarningIcon aria-hidden="true" size={21} />
      <span><strong>待核实　</strong>{inline(last)}</span>
    </div>}
  </>;
}

function answerBlocks(text: string, archive: boolean, inline: ReturnType<typeof createInline>) {
  const lines = text.split(/\r?\n/).map(line => line.trim());
  const blocks: ReactNode[] = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (!line) continue;
    if (line.includes("|") && lines[i + 1]?.includes("|")) {
      const headers = tableCells(line);
      const divider = tableCells(lines[i + 1]);
      if (headers.length > 1 && headers.length === divider.length && divider.every(cell => /^:?-{3,}:?$/.test(cell))) {
        const rows: string[][] = [];
        while (lines[i + 2 + rows.length]?.includes("|")) {
          const row = tableCells(lines[i + 2 + rows.length]);
          if (row.length !== headers.length) break;
          rows.push(row);
        }
        blocks.push(<div key={i} className="assistant-answer__table" role="region" aria-label="分析表格" tabIndex={0}>
          <table>
            <thead><tr>{headers.map((cell, n) => <th scope="col" key={n}>{inline(cell)}</th>)}</tr></thead>
            <tbody>{rows.map((row, r) => <tr key={r}>{row.map((cell, n) => <td key={n}>{inline(cell)}</td>)}</tr>)}</tbody>
          </table>
        </div>);
        i += 1 + rows.length;
        continue;
      }
    }
    const item = line.match(listItem);
    if (item) {
      const ordered = /^\d/.test(item[1]);
      const List = ordered ? "ol" : "ul";
      const items: ReactNode[] = [];
      let current: RegExpMatchArray | null = item;
      while (current && /^\d/.test(current[1]) === ordered) {
        items.push(<li key={i + items.length}>
          {ordered && <span className="assistant-answer__number">{current[1]}</span>}
          <span>{inline(current[2])}</span>
        </li>);
        current = lines[i + items.length]?.match(listItem);
      }
      blocks.push(<List role="list" key={i}>{items}</List>);
      i += items.length - 1;
      continue;
    }
    const heading = line.match(/^#{1,6}\s+(.+)$/);
    if (heading) {
      blocks.push(<h3 key={i}>{inline(heading[1])}</h3>);
      continue;
    }
    const labeled = line.replace(/^>\s*/, "")
      .replace(/^\*\*([^*]+)\*\*$/, "$1")
      .replace(/^\*\*(结论|待核实)([：:]?)\*\*/, "$1$2");
    const check = labeled.match(/^(待核实[：:])\s*(.+)$/);
    if (check) {
      blocks.push(<div key={i} className="assistant-answer__check">
        <WarningIcon aria-hidden="true" size={21} />
        <span><strong>{check[1]}</strong>{inline(check[2])}</span>
      </div>);
      continue;
    }
    if (/^结论[：:]/.test(labeled) || /^(?:>\s*)?\*\*[^*]+\*\*$/.test(line)) {
      blocks.push(<p key={i} className="assistant-answer__lead">{inline(labeled)}</p>);
      continue;
    }
    const parts = paragraphs(line, archive);
    if (archive && lines.length === 1 && parts.length >= 4 && parts[0].length <= 80) {
      return archivedAnswer(parts, inline);
    }
    for (const part of parts) {
      const lead = !blocks.length && parts.length > 1 && part.length <= 80;
      const prefix = !lead && parts.length > 1 ? part.match(/^[^*，。！？；：“”（）]{2,24}：/)?.[0] : undefined;
      blocks.push(<p key={i + "-" + blocks.length} className={lead ? "assistant-answer__lead" : undefined}>
        {prefix && <strong>{prefix}</strong>}{inline(part.slice(prefix?.length ?? 0))}
      </p>);
    }
  }
  return blocks;
}

export function AssistantAnswer(props: AnswerProps) {
  const content = cleanAnswer(props.text).trim();
  const scope = content.match(coverage);
  return <div className="assistant-answer">
    {answerBlocks(content.slice(scope?.[0].length ?? 0).trim(), !!scope, createInline(props))}
    {scope && <details className="assistant-answer__scope">
      <summary>已核对 {scope[1]} 封邮件节选 · 未覆盖全部邮箱</summary>
      {scope[0]}
    </details>}
  </div>;
}
