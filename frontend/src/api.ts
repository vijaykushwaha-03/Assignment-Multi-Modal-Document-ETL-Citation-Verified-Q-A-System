/** Contract between the UI and the backend. The demo adapter implements it today;
 *  an HTTP adapter replaces it without changing any component. */

/** x, y, width, height as fractions (0-1) of the page. */
export type Box = [number, number, number, number];

export type PageStatus = "pending" | "running" | "done" | "warning" | "failed";

export interface Issue {
  /** 0 means the whole document. */
  page: number;
  title: string;
  detail: string;
  retryable: boolean;
}

export interface Doc {
  id: string;
  company: string;
  title: string;
  pages: PageStatus[];
  tables: number;
  facts: number;
  tokens: number;
  seconds: number;
  issues: Issue[];
  /** Another document that shares most of its pages with this one. */
  similarTo?: string;
  similarPages?: number;
  /** Sent by the server, which also knows about whole-document steps. */
  state?: DocState;
}

export type Region =
  | { id: string; kind: "heading" | "text"; box: Box; text: string }
  | { id: string; kind: "table"; box: Box; rows: string[][] };

export interface PageData {
  /** Server-rendered page image. When present, the viewer shows it. */
  imageUrl?: string;
  scanned?: boolean;
  regions: Region[];
}

export interface Citation {
  docId: string;
  page: number;
  regionId: string;
  box: Box;
  label: string;
}

export interface Claim {
  text: string;
  citations: Citation[];
  warning?: string;
}

export type AskEvent =
  | { type: "step"; label: string }
  | { type: "claim"; claim: Claim }
  | { type: "missing"; text: string }
  | { type: "refusal"; text: string }
  | { type: "notice"; text: string }
  | { type: "error"; text: string }
  | { type: "done"; summary?: string };

export interface Api {
  readonly demo: boolean;
  readonly suggestions: string[];
  subscribeDocs(listener: (docs: Doc[]) => void, onConnection: (connected: boolean) => void): () => void;
  /** Retries one page, or everything that failed when `page` is omitted. */
  retry(docId: string, page?: number): Promise<void>;
  /** Resolves to a message for the user, if there is something to say. */
  upload(file: File): Promise<string | undefined>;
  getPage(docId: string, page: number): Promise<PageData>;
  ask(question: string, docIds: string[], signal: AbortSignal): AsyncIterable<AskEvent>;
}

export type DocState = "processing" | "failed" | "warnings" | "ready";

export function docState(doc: Doc): DocState {
  if (doc.state) return doc.state;
  if (doc.pages.some((p) => p === "pending" || p === "running")) return "processing";
  if (doc.pages.includes("failed")) return "failed";
  if (doc.pages.includes("warning")) return "warnings";
  return "ready";
}

export const finishedPages = (doc: Doc) =>
  doc.pages.filter((p) => p === "done" || p === "warning").length;
