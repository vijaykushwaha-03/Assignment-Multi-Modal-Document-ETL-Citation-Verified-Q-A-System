import { useEffect, useState } from "react";
import { finishedPages, type Api, type Citation, type Doc, type Entities, type Entity } from "./api";

const GROUPS: [keyof Entities, string][] = [["tables", "Tables"], ["charts", "Charts and diagrams"], ["metrics", "Metrics"], ["organisations", "Organisations"]];
const FIRST = 9; // three full rows on a wide screen

interface Props { api: Api; doc: Doc; onOpen: (docId: string, page: number, citation?: Citation) => void }

/** Everything extracted from one document. Each item opens its page with the source highlighted. */
export function Extracted({ api, doc, onOpen }: Props) {
  const [data, setData] = useState<Entities>();
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const version = `${doc.tables}/${doc.facts}/${finishedPages(doc)}`; // changes when a page is read again

  useEffect(() => {
    let live = true;
    setError("");
    api.entities(doc.id).then(
      (d) => live && setData(d),
      (e) => live && setError(e instanceof Error ? e.message : "The extracted data couldn't be loaded."),
    );
    return () => { live = false; };
  }, [api, doc.id, version, attempt]);

  const open = (e: Entity, i: number, group: string) =>
    onOpen(doc.id, e.page, { docId: doc.id, page: e.page, regionId: `${group}-${i}`, box: e.box, label: e.name });
  const groups = GROUPS.filter(([key]) => data?.[key].length);
  return (
    <section className="extracted" aria-label={`Extracted data of ${doc.company}`}>
      {error && <p role="alert">{error} <button onClick={() => setAttempt(attempt + 1)}>Try again</button></p>}
      {!data && !error && <p role="status">Loading…</p>}
      {data && !groups.length && <p>No tables, charts, metrics or organisations were found in this document.</p>}
      {data && groups.map(([key, title]) => <Group key={key} title={title} items={data[key]} onOpen={(e, i) => open(e, i, key)} />)}
    </section>
  );
}

function Group({ title, items, onOpen }: { title: string; items: Entity[]; onOpen: (e: Entity, i: number) => void }) {
  const [all, setAll] = useState(false);
  return (
    <div>
      <h4>{title} <span>{items.length}</span></h4>
      <ul>
        {(all ? items : items.slice(0, FIRST)).map((e, i) => (
          <li key={i}>
            <button title={e.name} onClick={() => onOpen(e, i)}><span>{e.name}</span><small>Page {e.page}: {e.detail}</small></button>
          </li>
        ))}
      </ul>
      {items.length > FIRST && (
        <button className="more" aria-expanded={all} aria-label={all ? `Show fewer: ${title}` : `Show all ${items.length}: ${title}`}
          onClick={() => setAll(!all)}>{all ? "Show fewer" : `Show all ${items.length}`}</button>
      )}
    </div>
  );
}