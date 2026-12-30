import { useRef, useState } from "react";
import { docState, finishedPages, type Api, type Doc, type PageStatus } from "./api";

const STATE_LABEL = { processing: "Processing", failed: "Needs attention", warnings: "Ready, with warnings", ready: "Ready" };
const PAGE_LABEL: Record<PageStatus, string> = { pending: "waiting", running: "processing", done: "done", warning: "done with a warning", failed: "failed" };
const num = (n: number) => n.toLocaleString("en-US");

interface Props { api: Api; docs: Doc[]; onOpen: (docId: string, page: number) => void }

export function Library({ api, docs, onOpen }: Props) {
  const input = useRef<HTMLInputElement>(null);
  const [message, setMessage] = useState("");
  const [uploading, setUploading] = useState(false);

  /** Runs an action and shows its result or error above the list. */
  const run = async (action: () => Promise<string | undefined | void>) => {
    setMessage("");
    try { setMessage((await action()) ?? ""); } catch (e) { setMessage(e instanceof Error ? e.message : "That didn't work. Try again."); }
  };
  const upload = async (files: File[]) => {
    if (!files.length) return;
    setUploading(true);
    await run(async () => {
      const notes: string[] = [];
      for (const file of files) {
        try {
          const note = await api.upload(file);
          if (note) notes.push(`${file.name}: ${note}`);
        } catch (e) { notes.push(`${file.name}: ${e instanceof Error ? e.message : "The upload failed."}`); }
      }
      return notes.join(" ");
    });
    setUploading(false);
    if (input.current) input.current.value = "";
  };

  return (
    <div className="library">
      <div className="lib-head">
        <h2>Library</h2>
        <button className="primary" disabled={uploading} onClick={() => input.current?.click()}>{uploading ? "Uploading…" : "Upload PDFs"}</button>
        <input ref={input} type="file" accept="application/pdf" multiple hidden onChange={(e) => upload([...(e.target.files ?? [])])} />
        <p className="hint">Public documents only. Text is sent to an outside AI service that keeps it.</p>
      </div>
      {message && <p className="notice" role="alert">{message}</p>}
      {docs.length === 0 && <p className="none">No documents yet. Upload an annual report or another PDF to start.</p>}
      <ul className="docs">
        {docs.map((d) => <DocRow key={d.id} doc={d} retry={(page) => run(() => api.retry(d.id, page))} onOpen={onOpen} />)}
      </ul>
      <div className="legend" aria-hidden="true">
        {(["done", "running", "pending", "warning", "failed"] as PageStatus[]).map((s) => (
          <span key={s}><i className={`cell ${s}`} />{s === "warning" ? "warning" : PAGE_LABEL[s]}</span>
        ))}
      </div>
    </div>
  );
}

function DocRow({ doc, retry, onOpen }: { doc: Doc; retry: (page?: number) => void; onOpen: Props["onOpen"] }) {
  const state = docState(doc);
  const saved = finishedPages(doc);
  const indexing = state === "processing" && saved === doc.pages.length;
  const failed = doc.pages.filter((p) => p === "failed").length;
  return (
    <li className="doc">
      <div className="doc-title">
        <h3>{doc.company}</h3>
        <p>{doc.title}</p>
      </div>
      <p className={`state ${state}`}>{STATE_LABEL[state]}</p>
      <div className="strip-wrap">
        <div className="strip" role="group" aria-label={`Pages of ${doc.company}`}>
          {doc.pages.map((p, i) => (
            <button key={i} className={`cell ${p}`} title={`Page ${i + 1}: ${PAGE_LABEL[p]}`}
              aria-label={`Open page ${i + 1}, ${PAGE_LABEL[p]}`} disabled={p === "pending" || p === "running"}
              onClick={() => onOpen(doc.id, i + 1)} />
          ))}
        </div>
        <p className="count">{saved} of {doc.pages.length} pages saved{indexing && ". Building the search index…"}</p>
      </div>
      <dl>
        <div><dt>Tables</dt><dd>{num(doc.tables)}</dd></div>
        <div><dt>Facts</dt><dd>{num(doc.facts)}</dd></div>
        <div><dt>AI tokens</dt><dd>{num(doc.tokens)}</dd></div>
        <div><dt>Time</dt><dd>{Math.floor(doc.seconds / 60)}m {doc.seconds % 60}s</dd></div>
      </dl>
      {doc.similarTo && (
        <p className="similar">{doc.similarPages} of {doc.pages.length} pages are the same as in {doc.similarTo}. Both are kept, because the other pages differ.</p>
      )}
      {doc.issues.length > 0 && (
        <ul className="issues">
          {doc.issues.map((issue, i) => {
            const status = issue.page ? doc.pages[issue.page - 1] : "failed";
            const busy = status === "running" || status === "pending";
            return (
              <li key={i} className={status}>
                <div><strong>{issue.page ? `Page ${issue.page}` : "Whole document"}: {issue.title}</strong><p>{issue.detail}</p></div>
                {issue.page > 0 && <button onClick={() => onOpen(doc.id, issue.page)}>View page</button>}
                {issue.retryable && (
                  <button onClick={() => retry(issue.page || undefined)} disabled={busy}>
                    {busy ? "Retrying…" : issue.page ? `Retry page ${issue.page}` : "Retry"}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {failed > 1 && <button className="retry-all" onClick={() => retry()}>Retry {failed} failed pages</button>}
    </li>
  );
}
