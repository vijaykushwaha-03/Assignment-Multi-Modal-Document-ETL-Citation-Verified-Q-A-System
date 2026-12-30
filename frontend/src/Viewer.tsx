import { useEffect, useRef, useState, type CSSProperties } from "react";
import type { Api, Box, Doc, PageData, Region } from "./api";
import type { Target } from "./Workspace";

const place = ([x, y, w, h]: Box): CSSProperties => ({ left: `${x * 100}%`, top: `${y * 100}%`, width: `${w * 100}%`, height: `${h * 100}%` });

interface Props { api: Api; docs: Doc[]; target: Target; onTarget: (t: Target) => void }

export function Viewer({ api, docs, target, onTarget }: Props) {
  const doc = docs.find((d) => d.id === target.docId) ?? docs[0];
  const key = `${doc.id}/${target.page}`;
  const [loaded, setLoaded] = useState<{ key: string; data?: PageData }>();
  const [zoom, setZoom] = useState(1);
  const [ratio, setRatio] = useState<{ key: string; value: number }>();
  const [broken, setBroken] = useState("");
  const mark = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let live = true;
    api.getPage(doc.id, target.page).then(
      (data) => live && setLoaded({ key, data }),
      () => live && setLoaded({ key }),
    );
    return () => { live = false; };
  }, [api, key, doc.id, target.page]);

  const current = loaded?.key === key ? loaded : undefined;
  const page = current?.data;
  // The highlight is placed once the page has its real shape, so it lands on the right spot.
  const ready = !page?.imageUrl || ratio?.key === key;
  useEffect(() => { mark.current?.scrollIntoView({ block: "center", inline: "center" }); }, [target.citation, ready, zoom]);

  const go = (n: number) => onTarget({ docId: doc.id, page: Math.min(doc.pages.length, Math.max(1, n)) });
  const issue = doc.issues.find((i) => i.page === target.page);

  return (
    <section className="viewer" aria-label="Document viewer">
      <div className="tools">
        <select aria-label="Document" value={doc.id} onChange={(e) => onTarget({ docId: e.target.value, page: 1 })}>
          {docs.map((d) => <option key={d.id} value={d.id}>{d.company === d.title.replace(/\.pdf$/i, "") ? d.title : `${d.company}, ${d.title}`}</option>)}
        </select>
        <span className="pager">
          <button aria-label="Previous page" disabled={target.page <= 1} onClick={() => go(target.page - 1)}>‹</button>
          <span>Page {target.page} of {doc.pages.length}</span>
          <button aria-label="Next page" disabled={target.page >= doc.pages.length} onClick={() => go(target.page + 1)}>›</button>
        </span>
        <span className="zoom">
          <button aria-label="Zoom out" disabled={zoom <= 0.75} onClick={() => setZoom(zoom - 0.25)}>−</button>
          <span>{Math.round(zoom * 100)}%</span>
          <button aria-label="Zoom in" disabled={zoom >= 2} onClick={() => setZoom(zoom + 0.25)}>+</button>
        </span>
      </div>
      {issue && <p className="page-issue"><strong>{issue.title}.</strong> {issue.detail}</p>}
      <div className="stage" tabIndex={0} aria-label="Page">
        <div className={page?.scanned ? "page scanned" : "page"}
          style={{ width: `${zoom * 100}%`, aspectRatio: ratio?.key === key ? ratio.value : undefined }}>
          {((current && !page) || broken === key) && <p className="blank">This page couldn't be loaded. Check that the server is running.</p>}
          {page?.imageUrl && broken !== key && (
            <img key={key} src={page.imageUrl} alt={`Page ${target.page} of ${doc.company}`} onError={() => setBroken(key)}
              onLoad={(e) => setRatio({ key, value: e.currentTarget.naturalWidth / e.currentTarget.naturalHeight })} />
          )}
          {page && !page.imageUrl && page.regions.map((r) => <SampleRegion key={r.id} region={r} />)}
          {page && !page.imageUrl && !page.regions.length && <p className="blank">Page {target.page} has no sample content in this demo.</p>}
          {page && ready && target.citation && <div ref={mark} className="mark" style={place(target.citation.box)} />}
        </div>
      </div>
    </section>
  );
}

function SampleRegion({ region }: { region: Region }) {
  if (region.kind !== "table") return <p className={`region ${region.kind}`} style={place(region.box)}>{region.text}</p>;
  const cols = region.rows[0].length - 1;
  return (
    <div className="region table" role="table" style={place(region.box)}>
      {region.rows.map((row, i) => (
        <div key={i} role="row" style={{ gridTemplateColumns: `50% repeat(${cols}, ${50 / cols}%)` }}>
          {row.map((c, j) => <span key={j} role="cell">{c}</span>)}
        </div>
      ))}
    </div>
  );
}
