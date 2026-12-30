/** Demo adapter. Companies, filings and figures here are invented. */
import type { Api, AskEvent, Box, Citation, Claim, Doc, Entities, PageData, PageStatus, Region } from "./api";

const pages = (count: number, special: Record<number, PageStatus> = {}): PageStatus[] =>
  Array.from({ length: count }, (_, i) => special[i + 1] ?? "done");

let docs: Doc[] = [
  {
    id: "alder", company: "Alder Instruments", title: "Annual report 2022", pages: pages(48),
    tables: 12, facts: 1126, tokens: 18400, seconds: 96, issues: [],
  },
  {
    id: "brightwater", company: "Brightwater Systems", title: "Annual report 2022",
    pages: pages(50, { 37: "failed" }), tables: 10, facts: 1388, tokens: 26900, seconds: 131, aiCalls: 19, aiErrors: 5,
    issues: [{
      page: 37, title: "Table could not be read",
      detail: "The vision model timed out 5 times. The other 49 pages are saved.", retryable: true,
    }],
  },
  {
    id: "corvane", company: "Corvane Energy", title: "Annual report 2022",
    pages: pages(36, { 22: "warning", 23: "warning", 34: "warning" }),
    tables: 8, facts: 704, tokens: 15200, seconds: 118,
    issues: [
      { page: 22, title: "Table continues on page 23", detail: "The two parts were joined: columns match. Check the rows if you rely on them.", retryable: false },
      { page: 34, title: "Scan is hard to read", detail: "OCR confidence is 0.71, below the 0.80 threshold.", retryable: true },
    ],
  },
  {
    id: "delmont", company: "Delmont Logistics", title: "Annual report 2021",
    pages: Array.from({ length: 28 }, (_, i): PageStatus => (i < 9 ? "done" : i < 11 ? "running" : "pending")),
    tables: 3, facts: 188, tokens: 4100, seconds: 27, issues: [],
  },
];

const listeners = new Set<(d: Doc[]) => void>();
const update = (id: string, change: (d: Doc) => Doc) => {
  docs = docs.map((d) => (d.id === id ? change(d) : d));
  listeners.forEach((l) => l(docs));
};
const setPage = (d: Doc, page: number, status: PageStatus): Doc => ({
  ...d, pages: d.pages.map((p, i) => (i === page - 1 ? status : p)),
});

// Two simulated workers finish Delmont's remaining pages.
let started = false;
function startWorkers() {
  if (started) return;
  started = true;
  const timer = setInterval(() => {
    const running = docs.find((d) => d.id === "delmont")?.pages.indexOf("running") ?? -1;
    if (running < 0) return clearInterval(timer);
    update("delmont", (d) => {
      const next = d.pages.indexOf("pending");
      const done = setPage(d, running + 1, "done");
      const moved = next < 0 ? done : setPage(done, next + 1, "running");
      return { ...moved, seconds: d.seconds + 2, facts: d.facts + 21, tables: d.tables + (running % 2), tokens: d.tokens + 310 };
    });
  }, 1500);
}

/** Box of one cell or full row, derived from an evenly spaced table. */
function cellBox(region: Region, row: number, col?: number): Box {
  if (region.kind !== "table") return region.box;
  const [x, y, w, h] = region.box;
  const rowH = h / region.rows.length;
  if (col === undefined) return [x, y + row * rowH, w, rowH];
  const label = w * 0.5;
  const colW = (w - label) / (region.rows[0].length - 1);
  return [x + label + (col - 1) * colW, y + row * rowH, colW, rowH];
}

const h = (id: string, y: number, text: string): Region => ({ id, kind: "heading", box: [0.1, y, 0.8, 0.04], text });
const t = (id: string, y: number, height: number, text: string): Region => ({ id, kind: "text", box: [0.1, y, 0.8, height], text });
const tbl = (id: string, y: number, rows: string[][]): Region => ({ id, kind: "table", box: [0.1, y, 0.8, rows.length * 0.036], rows });

const content: Record<string, PageData> = {
  "alder/12": { regions: [
    h("h", 0.09, "Item 1A. Risk factors"),
    t("p1", 0.16, 0.1, "We rely on a limited number of suppliers for precision optical components. Two suppliers provided most of the optical assemblies we purchased in 2022, and we do not hold long-term supply agreements with either."),
    t("p2", 0.29, 0.1, "Lead times for semiconductors lengthened during 2022. Longer lead times delayed some customer shipments and required us to hold more inventory than in previous years."),
  ] },
  "alder/31": { regions: [
    h("h", 0.09, "Operating expenses"),
    t("p1", 0.15, 0.05, "The table below shows operating expenses for the years ended December 31 (in millions)."),
    tbl("t1", 0.23, [["", "2022", "2021"], ["Research and development", "$468.3", "$412.6"], ["Sales and marketing", "302.1", "288.4"], ["General and administrative", "141.7", "139.0"], ["Total operating expenses", "$912.1", "$840.0"]]),
    t("p2", 0.45, 0.08, "Research and development increased mainly because of higher headcount in our imaging group and prototype costs."),
  ] },
  "brightwater/14": { regions: [
    h("h", 0.09, "Supply chain risks"),
    t("p1", 0.16, 0.1, "Our servers are assembled by contract manufacturers located in one region. A natural disaster, port closure or trade restriction in that region could interrupt production for an extended period."),
    t("p2", 0.29, 0.08, "We may be unable to pass higher component and freight costs on to customers under fixed-price contracts."),
  ] },
  "brightwater/29": { regions: [
    h("h", 0.09, "Results of operations"),
    t("p1", 0.15, 0.05, "Selected operating expenses for fiscal years ended September 30 (in millions)."),
    tbl("t1", 0.23, [["", "2022", "2021"], ["Research and development", "$1,191.0", "$1,284.0"], ["Selling, general and administrative", "974.5", "951.2"], ["Restructuring", "88.0", "-"]]),
    t("p2", 0.42, 0.08, "Research and development decreased after we ended two storage programs in the first quarter."),
  ] },
  "corvane/18": { regions: [
    h("h", 0.09, "Selected expenses"),
    t("p1", 0.15, 0.05, "For the year ended December 31, 2022 (in millions)."),
    tbl("t1", 0.23, [["", "2022"], ["Exploration", "$214.8"], ["Research and development", "96.4"], ["Depreciation", "530.2"]]),
  ] },
  "corvane/22": { regions: [
    h("h", 0.6, "Note 9. Long-term debt"),
    t("p1", 0.66, 0.04, "As of December 31, 2022 (in millions)."),
    tbl("t1", 0.73, [["", "2022"], ["Senior notes due 2026", "$750.0"], ["Senior notes due 2031", "600.0"]]),
  ] },
  "corvane/23": { regions: [
    tbl("t1", 0.08, [["(continued)", "2022"], ["Term loan", "$275.0"], ["Unamortized issuance costs", "(11.0)"], ["Total long-term debt", "$1,614.0"]]),
    t("p1", 0.27, 0.07, "The term loan carries a variable rate and matures in 2025."),
  ] },
  "corvane/34": { scanned: true, regions: [
    h("h", 0.09, "Appendix C. Site inspection record"),
    t("p1", 0.16, 0.1, "Insp?ction carried out at well pad 7. Pressure re4dings within limits. Follow-up requ1red on valve set B before next quarter."),
  ] },
};

/** The other tables of each document, one a page on pages without written content. */
const TITLES = ["Balance sheets", "Statements of cash flows", "Revenue by region", "Inventories", "Property and equipment", "Lease obligations",
  "Income taxes", "Share-based compensation", "Goodwill", "Accrued liabilities", "Pension plans", "Quarterly results", "Subsidiaries"];
const generated = (doc: Doc) => {
  const written = Object.entries(content).filter(([key, p]) => key.startsWith(`${doc.id}/`) && p.regions.some((r) => r.kind === "table")).length;
  const free = doc.pages.flatMap((p, i) => (p === "done" && i > 0 && !content[`${doc.id}/${i + 1}`] ? [i + 1] : []));
  return new Map(TITLES.slice(0, Math.max(0, doc.tables - written)).flatMap((title, i) => (free[i * 2] ? [[free[i * 2], title] as const] : [])));
};
const generatedPage = (title: string, page: number): PageData => ({ regions: [
  h("h", 0.09, title),
  tbl("t1", 0.16, [["(in millions)", "2021"], ["Beginning of year", `$${page * 7}.4`], ["Changes during the year", `${page}.2`], ["End of year", `$${page * 8}.6`]]),
] });

function extracted(doc: Doc): Entities {
  const own = Object.entries(content).filter(([key]) => key.startsWith(`${doc.id}/`));
  const all: [number, PageData][] = own.map(([key, data]) => [Number(key.split("/")[1]), data]);
  generated(doc).forEach((title, page) => all.push([page, generatedPage(title, page)]));
  const result: Entities = { tables: [], charts: [], metrics: [], organisations: [] };
  for (const [page, { regions }] of all.sort((a, b) => a[0] - b[0])) {
    for (const r of regions) {
      if (r.kind !== "table") continue;
      const heading = regions.find((x) => x.kind === "heading");
      const joined = r.rows[0][0] === "(continued)";
      result.tables.push({
        name: heading?.kind === "heading" ? heading.text : "Untitled table", page, box: r.box,
        detail: `${r.rows.length - 1} rows${joined ? `, continues from page ${page - 1}` : ""}`,
      });
      const metric = r.rows.findIndex((row) => row[0] === "Research and development");
      if (metric > 0) result.metrics.push({ name: "Research and development expense", detail: r.rows[0].slice(1).reverse().join(", "), page, box: cellBox(r, metric, 1) });
    }
  }
  return result;
}

function cite(docId: string, page: number, regionId: string, label: string, row?: number, col?: number): Citation {
  const region = content[`${docId}/${page}`].regions.find((r) => r.id === regionId)!;
  return { docId, page, regionId, label, box: row === undefined ? region.box : cellBox(region, row, col) };
}

interface Sample { q: string; claims: Claim[]; missing?: { docId: string; text: string }; refusal?: string }

const samples: Sample[] = [
  {
    q: "Compare R&D spending in 2021 and 2022 for these companies",
    claims: [
      { text: "Alder Instruments raised R&D from $412.6 million to $468.3 million, up 13.5%.", citations: [cite("alder", 31, "t1", "2021", 1, 2), cite("alder", 31, "t1", "2022", 1, 1)] },
      { text: "Brightwater Systems cut R&D from $1,284.0 million to $1,191.0 million, down 7.2%.", citations: [cite("brightwater", 29, "t1", "2021", 1, 2), cite("brightwater", 29, "t1", "2022", 1, 1)], warning: "Brightwater's fiscal year ends in September, not December." },
      { text: "Corvane Energy spent $96.4 million on R&D in 2022.", citations: [cite("corvane", 18, "t1", "2022", 2, 1)] },
    ],
    missing: { docId: "corvane", text: "Corvane Energy's 2021 R&D spending is not in the uploaded documents, so its change can't be calculated." },
  },
  {
    q: "What supply chain risks were disclosed?",
    claims: [
      { text: "Alder Instruments depends on a small number of suppliers for optical components and has no long-term agreements with its two largest.", citations: [cite("alder", 12, "p1", "Risk factors")] },
      { text: "Alder Instruments also reported longer semiconductor lead times, which delayed some shipments.", citations: [cite("alder", 12, "p2", "Risk factors")] },
      { text: "Brightwater Systems relies on contract manufacturers in a single region, so a local disruption could interrupt production.", citations: [cite("brightwater", 14, "p1", "Supply chain risks")] },
    ],
  },
  {
    q: "What is Corvane Energy's total long-term debt?",
    claims: [
      { text: "Corvane Energy's total long-term debt was $1,614.0 million at December 31, 2022.", citations: [cite("corvane", 23, "t1", "Total", 3, 1), cite("corvane", 22, "t1", "First part of table")], warning: "This table was joined across pages 22 and 23." },
    ],
  },
  {
    q: "What was Alder Instruments' R&D spending in 2023?",
    claims: [],
    refusal: "I can't answer this from the selected documents. No 2023 figures were found for Alder Instruments. Its uploaded report covers 2021 and 2022.",
  },
];

const wait = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    if (signal.aborted) return reject(signal.reason);
    const id = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => { clearTimeout(id); reject(signal.reason); }, { once: true });
  });

export const demoApi: Api = {
  demo: true,
  async suggest(docIds) {
    return samples.filter((s) => (s.refusal ? docIds.includes("alder") : s.claims.some((c) => c.citations.every((x) => docIds.includes(x.docId))))).map((s) => s.q);
  },
  subscribeDocs(listener) {
    listeners.add(listener);
    listener(docs);
    startWorkers();
    return () => { listeners.delete(listener); };
  },
  async retry(docId, page) {
    const doc = docs.find((d) => d.id === docId)!;
    const targets = page ? [page] : doc.pages.flatMap((p, i) => (p === "failed" ? [i + 1] : []));
    targets.forEach((n) => {
      update(docId, (d) => setPage(d, n, "running"));
      setTimeout(() => update(docId, (d) => ({
        ...setPage(d, n, "done"), seconds: d.seconds + 4, issues: d.issues.filter((i) => i.page !== n),
      })), 1800);
    });
  },
  async remove(docId) {
    docs = docs.filter((d) => d.id !== docId);
    listeners.forEach((l) => l(docs));
  },
  async upload() {
    throw new Error("Uploading needs the backend, which isn't connected yet. This demo uses four sample documents.");
  },
  async entities(docId) {
    return extracted(docs.find((d) => d.id === docId)!);
  },
  async getPage(docId, page) {
    const title = generated(docs.find((d) => d.id === docId)!).get(page);
    return content[`${docId}/${page}`] ?? (title ? generatedPage(title, page) : { regions: [] });
  },
  async *ask(question, docIds, signal): AsyncIterable<AskEvent> {
    const sample = samples.find((s) => s.q.toLowerCase() === question.trim().toLowerCase());
    if (!sample) {
      yield { type: "notice", text: "The demo only answers the suggested questions. Your own questions will work once the backend is connected." };
      yield { type: "done" };
      return;
    }
    yield { type: "step", label: "Planning the search" };
    await wait(500, signal);
    yield { type: "step", label: `Searching ${docIds.length} ${docIds.length === 1 ? "document" : "documents"}` };
    await wait(700, signal);
    const claims = sample.claims.filter((c) => c.citations.every((x) => docIds.includes(x.docId)));
    if (!claims.length) {
      yield { type: "refusal", text: sample.refusal ?? "I can't answer this from the selected documents. Try adding more documents to the search." };
      yield { type: "done" };
      return;
    }
    yield { type: "step", label: "Checking each claim against its source" };
    for (const claim of claims) {
      await wait(650, signal);
      yield { type: "claim", claim };
    }
    if (sample.missing && docIds.includes(sample.missing.docId)) yield { type: "missing", text: sample.missing.text };
    yield { type: "done", summary: `${claims.length} ${claims.length === 1 ? "claim" : "claims"} checked against the source` };
  },
};
