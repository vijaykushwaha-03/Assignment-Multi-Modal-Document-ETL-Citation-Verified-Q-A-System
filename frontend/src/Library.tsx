import { Fragment, useEffect, useRef, useState } from "react";
import { docState, finishedPages, type Api, type Citation, type Doc, type PageStatus } from "./api";
import { Extracted } from "./Extracted";

const STATE_LABEL = { processing: "Processing", failed: "Needs attention", warnings: "Complete, with warnings", ready: "Complete" };
const PAGE_LABEL: Record<PageStatus, string> = { pending: "waiting", running: "processing", done: "done", warning: "done with a warning", failed: "failed" };
const num = (n: number) => n.toLocaleString("en-US");
/** Lets a long file name wrap after "_" or "-" instead of in the middle of a word. */
const breakable = (name: string) => name.split(/(?<=[_-])/).map((part, i) => <Fragment key={i}>{part}<wbr /></Fragment>);

interface Props { api: Api; docs: Doc[]; onOpen: (docId: string, page: number, citation?: Citation) => void }

export function Library({ api, docs, onOpen }: Props) {
  const input = useRef<HTMLInputElement>(null);
  const [message, setMessage] = useState("");
  const [uploading, setUploading] = useState("");

  /** Runs an action and shows its result or error above the list. */
  const run = async (action: () => Promise<string | undefined | void>) => {
    setMessage("");
    try { setMessage((await action()) ?? ""); } catch (e) { setMessage(e instanceof Error ? e.message : "That didn't work. Try again."); }
  };
  const upload = async (files: File[]) => {
    if (!files.length) return;
    await run(async () => {
      const notes: string[] = [];
      for (const file of files) {
        setUploading(file.name);
        try {
          const note = await api.upload(file);
          if (note) notes.push(`${file.name}: ${note}`);
        } catch (e) { notes.push(`${file.name}: ${e instanceof Error ? e.message : "The upload failed."}`); }
      }
      return notes.join(" ");
    });
    setUploading("");
    if (input.current) input.current.value = "";
  };

  return (
    <div className="library">
      <div className="lib-head">
        <h2>Library</h2>
        <button className="primary" disabled={!!uploading} onClick={() => input.current?.click()}>{uploading ? "Uploading…" : "Upload PDFs"}</button>
        <input ref={input} type="file" accept="application/pdf" multiple hidden onChange={(e) => upload([...(e.target.files ?? [])])} />
      </div>
      {message && <p className="notice" role="alert">{message}</p>}
      {docs.length === 0 && !uploading && <p className="none">No documents yet. Upload an annual report or another PDF to start.</p>}
      <ul className="docs">
        {uploading && (
          <li className="doc">
            <div className="doc-title"><h3>{breakable(uploading)}</h3></div>
            <p className="state processing">Uploading</p>
            <div className="strip-wrap"><p className="count">Sending the file and checking for duplicates…</p></div>
          </li>
        )}
        {docs.map((d) => <DocRow key={d.id} api={api} doc={d} retry={(page) => run(() => api.retry(d.id, page))}
          remove={() => run(async () => { await api.remove(d.id); return `${d.company} was deleted.`; })} onOpen={onOpen} />)}
      </ul>
      <div className="legend" aria-hidden="true">
        {(["done", "running", "pending", "warning", "failed"] as PageStatus[]).map((s) => (
          <span key={s}><i className={`cell ${s}`} />{s === "warning" ? "warning" : PAGE_LABEL[s]}</span>
        ))}
      </div>
    </div>
  );
}

interface RowProps { api: Api; doc: Doc; retry: (page?: number) => void; remove: () => Promise<void>; onOpen: Props["onOpen"] }

function DocRow({ api, doc, retry, remove, onOpen }: RowProps) {
  const [showing, setShowing] = useState(false);
  const [asking, setAsking] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const deleteButton = useRef<HTMLButtonElement>(null);
  const cancel = () => { setAsking(false); deleteButton.current?.focus(); };
  const confirm = async () => { setDeleting(true); await remove(); setDeleting(false); setAsking(false); };
  const state = docState(doc);
  const saved = finishedPages(doc);
  const indexing = state === "processing" && saved === doc.pages.length;
  const failed = doc.pages.filter((p) => p === "failed").length;
  const waiting = state === "processing" && !indexing && !doc.pages.includes("running");
  const [waitedLong, setWaitedLong] = useState(false);
  useEffect(() => {
    setWaitedLong(false);
    if (!waiting) return;
    const timer = setTimeout(() => setWaitedLong(true), 15000);
    return () => clearTimeout(timer);
  }, [waiting, saved]);

  const total = doc.pages.length;
  const progress =
    state !== "processing" ? `${saved} of ${total} pages saved`
    : indexing ? `Step 2 of 2: building the search index. All ${total} pages are read.`
    : waitedLong ? `Still waiting, ${saved} of ${total} pages read. Check that the worker is running.`
    : waiting && saved === 0 ? "Waiting to start…"
    : `Step 1 of 2: reading pages, ${saved} of ${total} (${Math.floor((100 * saved) / total)}%)`;
  // A file without a report title would only repeat its own name here.
  const subtitle = doc.title.replace(/\.pdf$/i, "") === doc.company ? `PDF, ${total} ${total === 1 ? "page" : "pages"}` : doc.title;
  return (
    <li className="doc">
      <div className="doc-title">
        <h3>{breakable(doc.company)}</h3>
        <p>{subtitle}</p>
      </div>
      <p className={`state ${state}`} role="status">{waiting && saved === 0 ? "Waiting" : STATE_LABEL[state]}</p>
      <div className="strip-wrap">
        <div className="strip" role="group" aria-label={`Pages of ${doc.company}`}>
          {doc.pages.map((p, i) => (
            <button key={i} className={`cell ${p}`} title={`Page ${i + 1}: ${PAGE_LABEL[p]}`}
              aria-label={`Open page ${i + 1}, ${PAGE_LABEL[p]}`} disabled={p === "pending" || p === "running"}
              onClick={() => onOpen(doc.id, i + 1)} />
          ))}
        </div>
        <p className="count">{progress}</p>
      </div>
      <div className="side">
      <dl>
        <div><dt>Tables</dt><dd>{num(doc.tables)}</dd></div>
        <div><dt>Facts</dt><dd>{num(doc.facts)}</dd></div>
        <div><dt>AI tokens</dt><dd>{num(doc.tokens)}</dd></div>
        <div><dt>Time</dt><dd>{Math.floor(doc.seconds / 60)}m {doc.seconds % 60}s</dd></div>
      </dl>
      {!!doc.aiErrors && <p className="ai-errors">AI calls failed: {num(doc.aiErrors)}{doc.aiCalls ? ` of ${num(doc.aiCalls)}` : ""}</p>}
      <div className="actions">
      {(state !== "processing" || showing) && (
        <button aria-label={`Extracted data of ${doc.company}`} aria-expanded={showing} onClick={() => setShowing(!showing)}>Extracted data</button>
      )}
      <button ref={deleteButton} className="delete" aria-label={`Delete ${doc.company}`} aria-expanded={asking} disabled={deleting} onClick={() => setAsking(!asking)}>Delete</button>
      </div>
      </div>
      {asking && (
        <div className="confirm" role="group" aria-label={`Confirm deleting ${doc.company}`} onKeyDown={(e) => { if (e.key === "Escape" && !deleting) cancel(); }}>
          <p><strong>Delete {doc.company}?</strong> This also deletes the saved questions and answers that included it. You can't undo this.</p>
          <button autoFocus disabled={deleting} onClick={cancel}>Cancel</button>
          <button className="danger" disabled={deleting} onClick={confirm}>{deleting ? "Deleting…" : "Delete document"}</button>
        </div>
      )}
      {showing && <Extracted api={api} doc={doc} onOpen={onOpen} />}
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
