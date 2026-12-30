import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import type { Citation, Doc } from "./api";
import { demoApi } from "./demoApi";
import { httpApi } from "./httpApi";
import { Library } from "./Library";
import { Workspace, type Target } from "./Workspace";
import "./styles.css";

// Add ?demo to the address to try the interface without a backend.
const api = new URLSearchParams(location.search).has("demo") ? demoApi : httpApi;
type View = "library" | "ask";
const readView = (): View => (location.hash === "#ask" ? "ask" : "library");

function App() {
  const [docs, setDocs] = useState<Doc[]>();
  const [connected, setConnected] = useState(true);
  const [view, setView] = useState<View>(readView);
  const [target, setTarget] = useState<Target>({ docId: "", page: 1 });

  useEffect(() => api.subscribeDocs(setDocs, setConnected), []);
  useEffect(() => {
    const onHash = () => setView(readView());
    addEventListener("hashchange", onHash);
    return () => removeEventListener("hashchange", onHash);
  }, []);

  // A deleted document must not leave its page number or highlight on another one.
  const shown = docs?.some((d) => d.id === target.docId) ? target : { docId: "", page: 1 };

  const openPage = (docId: string, page: number, citation?: Citation) => {
    setTarget({ docId, page, citation });
    setView("ask"); // at once, because the viewer can only scroll to the highlight while it is visible
    location.hash = "ask";
  };

  return (
    <div className="app">
      <header className="bar">
        <h1>Document Q&amp;A</h1>
        <nav aria-label="Main">
          <a href="#library" aria-current={view === "library" ? "page" : undefined}>Library</a>
          <a href="#ask" aria-current={view === "ask" ? "page" : undefined}>Ask</a>
        </nav>
        {api.demo && <p className="demo">Demo with invented sample data</p>}
      </header>
      {!connected && <p className="offline" role="alert">Can't reach the server. Trying again…</p>}
      {!docs && connected && <p className="loading">Loading…</p>}
      {docs && (
        <>
          <main hidden={view !== "library"}><Library api={api} docs={docs} onOpen={openPage} /></main>
          <main hidden={view !== "ask"} className="ask-main"><Workspace api={api} docs={docs} target={shown} onTarget={setTarget} /></main>
        </>
      )}
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<StrictMode><App /></StrictMode>);
