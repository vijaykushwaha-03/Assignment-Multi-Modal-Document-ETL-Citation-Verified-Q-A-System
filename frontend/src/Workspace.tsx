import { useEffect, useRef, useState, type FormEvent } from "react";
import { docState, type Api, type Citation, type Claim, type Doc } from "./api";
import { Viewer } from "./Viewer";

export interface Target { docId: string; page: number; citation?: Citation }

interface Turn {
  id: number;
  question: string;
  step?: string;
  claims: Claim[];
  missing?: string;
  refusal?: string;
  notices: string[];
  error?: string;
  summary?: string;
}

interface Props { api: Api; docs: Doc[]; target: Target; onTarget: (t: Target) => void }

export function Workspace({ api, docs, target, onTarget }: Props) {
  const usable = docs.filter((d) => docState(d) !== "processing");
  const [excluded, setExcluded] = useState<string[]>([]);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const abort = useRef<AbortController | null>(null);
  const end = useRef<HTMLDivElement>(null);
  const viewer = useRef<HTMLDivElement>(null);
  const scope = usable.filter((d) => !excluded.includes(d.id)).map((d) => d.id);

  useEffect(() => () => abort.current?.abort(), []);
  useEffect(() => { if (turns.length) end.current?.scrollIntoView({ block: "nearest" }); }, [turns]);

  const ask = async (question: string) => {
    if (busy || !question.trim() || !scope.length) return;
    const id = Date.now();
    const patch = (change: (t: Turn) => Partial<Turn>) =>
      setTurns((all) => all.map((t) => (t.id === id ? { ...t, ...change(t) } : t)));
    const control = new AbortController();
    abort.current = control;
    setText("");
    setBusy(true);
    setTurns((all) => [...all, { id, question, claims: [], notices: [] }]);
    try {
      for await (const e of api.ask(question, scope, control.signal)) {
        if (e.type === "step") patch(() => ({ step: e.label }));
        else if (e.type === "claim") patch((t) => ({ claims: [...t.claims, e.claim] }));
        else if (e.type === "missing") patch(() => ({ missing: e.text }));
        else if (e.type === "refusal") patch(() => ({ refusal: e.text }));
        else if (e.type === "notice") patch((t) => ({ notices: [...t.notices, e.text] }));
        else if (e.type === "error") patch(() => ({ error: e.text }));
        else patch(() => ({ summary: e.summary }));
      }
    } catch (e) {
      const reason = e instanceof Error && !(e instanceof TypeError) ? e.message : "The connection was lost. Ask again to retry.";
      patch(() => ({ error: control.signal.aborted ? "Stopped. Any claims above were already checked." : reason }));
    } finally {
      patch(() => ({ step: undefined }));
      setBusy(false);
    }
  };

  const openCitation = (citation: Citation) => {
    onTarget({ docId: citation.docId, page: citation.page, citation });
    if (matchMedia("(max-width: 900px)").matches) viewer.current?.scrollIntoView({ behavior: "smooth" });
  };

  const submit = (e: FormEvent) => { e.preventDefault(); ask(text); };

  return (
    <div className="workspace">
      <section className="chat" aria-label="Questions and answers">
        <fieldset className="scope">
          <legend>Search in</legend>
          {docs.length === 0 && <span className="off">No documents yet. Upload one in the Library.</span>}
          {docs.map((d) => {
            const ready = usable.includes(d);
            const twice = docs.some((o) => o !== d && o.company === d.company);
            return (
              <label key={d.id} className={ready ? "" : "off"} title={d.title}>
                <input type="checkbox" disabled={!ready} checked={scope.includes(d.id)}
                  onChange={() => setExcluded((x) => (x.includes(d.id) ? x.filter((i) => i !== d.id) : [...x, d.id]))} />
                {d.company}{twice && `, ${d.title}`}{!ready && " (processing)"}
              </label>
            );
          })}
        </fieldset>

        <div className="turns" aria-live="polite">
          {turns.length === 0 && (
            <div className="empty">
              <h2>Ask about your documents</h2>
              <p>Every claim links to the page it came from. If the documents don't have the answer, you'll be told.</p>
            </div>
          )}
          {turns.map((t) => (
            <article key={t.id}>
              <h3>{t.question}</h3>
              {t.claims.map((c, i) => (
                <div key={i} className="claim">
                  <p>{c.text}</p>
                  <div className="cites">
                    {c.citations.map((x, j) => (
                      <button key={j} className={target.citation === x ? "cite on" : "cite"} aria-pressed={target.citation === x}
                        title={docs.find((d) => d.id === x.docId)?.title} onClick={() => openCitation(x)}>
                        {docs.find((d) => d.id === x.docId)?.company.split(/[\s,]/)[0]} p. {x.page}, {x.label}
                      </button>
                    ))}
                  </div>
                  {c.warning && <p className="warn">{c.warning}</p>}
                </div>
              ))}
              {t.missing && <p className="gap"><strong>Not found.</strong> {t.missing}</p>}
              {t.refusal && <p className="gap"><strong>No answer found.</strong> {t.refusal}</p>}
              {t.notices.map((n, i) => <p key={i} className="notice">{n}</p>)}
              {t.error && <p className="notice">{t.error}</p>}
              {t.step && <p className="step">{t.step}…</p>}
              {t.summary && <p className="summary">{t.summary}</p>}
            </article>
          ))}
          <div ref={end} />
        </div>

        <div className="composer">
          <div className="suggest">
            {api.suggestions.filter((s) => !turns.some((t) => t.question === s)).map((s) => (
              <button key={s} disabled={busy || !scope.length} onClick={() => ask(s)}>{s}</button>
            ))}
          </div>
          <form onSubmit={submit}>
            <input aria-label="Your question" value={text} onChange={(e) => setText(e.target.value)}
              placeholder={scope.length ? "Ask a question" : "Select at least one document"} disabled={!scope.length} />
            {busy
              ? <button type="button" onClick={() => abort.current?.abort()}>Stop</button>
              : <button className="primary" disabled={!text.trim() || !scope.length}>Ask</button>}
          </form>
        </div>
      </section>
      <div ref={viewer} className="viewer-slot">{docs.length > 0 && <Viewer api={api} docs={docs} target={target} onTarget={onTarget} />}</div>
    </div>
  );
}
