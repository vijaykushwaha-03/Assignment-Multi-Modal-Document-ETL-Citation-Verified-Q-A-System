/** Adapter for the real backend. */
import type { Api, AskEvent, Doc, DocState, Issue, PageStatus } from "./api";

interface ServerDoc {
  id: string;
  filename: string;
  company: string | null;
  title: string | null;
  status: DocState;
  pages: PageStatus[];
  tables: number;
  facts: number;
  tokens: number;
  seconds: number;
  ai_calls?: number;
  ai_errors?: number;
  issues: Issue[];
  similar_to: string | null;
  similar_pages: number | null;
  duplicate: "file" | "content" | null;
}

const toDoc = (d: ServerDoc): Doc => ({
  ...d, company: d.company ?? d.filename.replace(/\.pdf$/i, ""), title: d.title ?? d.filename, state: d.status,
  similarTo: d.similar_to ?? undefined, similarPages: d.similar_pages ?? undefined,
  aiCalls: d.ai_calls, aiErrors: d.ai_errors,
});

async function check(response: Response): Promise<Response> {
  if (response.ok) return response;
  const body = await response.json().catch(() => null);
  throw new Error(typeof body?.detail === "string" ? body.detail : "The server couldn't do that. Try again.");
}

const request = (path: string, init?: RequestInit) =>
  fetch(`/api${path}`, init).catch((e) => {
    if (init?.signal?.aborted) throw e;
    throw new Error("Can't reach the server. Check that the backend is running.");
  }).then(check);

/** Reads server-sent events from a POST response, which EventSource does not support. */
async function* events(response: Response): AsyncIterable<AskEvent> {
  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      buffer += value;
      const parts = buffer.split("\n\n");
      buffer = parts.pop()!;
      for (const part of parts) if (part.startsWith("data: ")) yield JSON.parse(part.slice(6));
    }
  } finally {
    reader.cancel().catch(() => undefined);
  }
}

export const httpApi: Api = {
  demo: false,
  async suggest(docIds) {
    return (await request(`/suggestions?${docIds.map((id) => `doc=${id}`).join("&")}`)).json();
  },
  subscribeDocs(listener, onConnection) {
    const source = new EventSource("/api/events"); // reconnects by itself
    source.onmessage = (e) => { onConnection(true); listener((JSON.parse(e.data) as ServerDoc[]).map(toDoc)); };
    source.onerror = () => onConnection(false);
    return () => source.close();
  },
  async retry(docId, page) {
    await request(`/documents/${docId}/retry${page ? `?page=${page}` : ""}`, { method: "POST" });
  },
  async remove(docId) {
    await request(`/documents/${docId}`, { method: "DELETE" });
  },
  async upload(file) {
    const form = new FormData();
    form.append("file", file);
    const response = await request("/documents", { method: "POST", body: form });
    const doc: ServerDoc = await response.json();
    if (!doc.duplicate) return undefined;
    const name = [doc.company, doc.title ?? doc.filename].filter(Boolean).join(", ");
    return doc.duplicate === "file"
      ? `This file was already uploaded as ${name}. Nothing was added.`
      : `Every page matches ${name}, which is already here. Nothing was added.`;
  },
  async entities(docId) {
    const response = await request(`/documents/${docId}/entities`).catch((e: Error) => {
      // An older backend answers with the framework's own "Not Found".
      throw e.message === "Not Found" ? new Error("The running backend is an older version. Restart it to see the extracted data.") : e;
    });
    return response.json();
  },
  async getPage(docId, page) {
    return { imageUrl: `/api/documents/${docId}/pages/${page}/image`, regions: [] };
  },
  async *ask(question, docIds, signal) {
    const response = await request("/ask", {
      method: "POST", signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, document_ids: docIds }),
    });
    let finished = false;
    for await (const event of events(response)) {
      finished ||= event.type === "done" || event.type === "error";
      yield event;
    }
    if (!finished) throw new Error("The connection was lost. Ask again to retry.");
  },
};
