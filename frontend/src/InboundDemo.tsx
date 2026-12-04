import { useEffect, useState } from "react";
import { Check, Copy, PhoneIncoming, RefreshCw, Save } from "lucide-react";
import { AuthUser, ElevenLabsAgent, KnowledgeTree, request } from "./api";

type Config = { number: string; agent_id: string; source: string; transport: string; authentication: string };
type Call = { conversation_id: string; agent_id: string; caller: string | null; outcome: string; completed_at: string; callback_status: string };
type Demo = { config: Config | null; calls: Call[] };
const empty: Config = { number: "", agent_id: "", source: "", transport: "tls", authentication: "acl" };

export function InboundDemo({ user, agents, tree }: { user: AuthUser; agents: ElevenLabsAgent[]; tree: KnowledgeTree }) {
  const [demo, setDemo] = useState<Demo | null>(null);
  const [form, setForm] = useState(empty);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState("");
  const admin = user.role !== "user";
  useEffect(() => {
    let active = true;
    request<Demo>("/api/inbound-demo").then((value) => {
      if (active) { setDemo(value); setForm(value.config ?? empty); }
    }).catch((err) => { if (active) setError(err.message); });
    return () => { active = false; };
  }, []);
  const run = async (path: string, options?: RequestInit) => {
    setBusy(true);
    setError("");
    try { setDemo(await request<Demo>(path, options)); }
    catch (err) { setError(err instanceof Error ? err.message : "Operazione non riuscita"); }
    finally { setBusy(false); }
  };
  const copy = async (value: string) => {
    try { await navigator.clipboard.writeText(value); setCopied(value); }
    catch { setError("Copia non disponibile: seleziona il testo."); }
  };
  const config = demo?.config;
  const calls = demo?.calls ?? [];
  const documents = [
    ...tree.areas.flatMap((area) => area.modules.flatMap((module) =>
      module.documents.map((doc) => ({ id: doc.id, label: `${area.name} / ${module.name} / ${doc.source}` })))),
    ...tree.unassigned_documents.map((doc) => ({ id: doc.id, label: doc.source })),
  ];
  const field = (key: keyof Config, value: string) => setForm((current) => ({ ...current, [key]: value }));
  const port = config?.transport === "tls" ? 5061 : 5060;
  const sip = config && `sip:${config.number}@sip.rtc.elevenlabs.io:${port};transport=${config.transport}`;
  const callback = (call: Call, action: "simulate" | "complete") =>
    run(`/api/inbound-demo/calls/${encodeURIComponent(call.conversation_id)}/callback/${action}`, { method: "PUT" });

  return <section className="inbound-demo">
    {error && <p className="error-banner" role="alert">{error}</p>}
    <section className="workspace-panel">
      <div className="panel-heading"><h2>Numero demo</h2><PhoneIncoming size={20} /></div>
      <strong>{config?.number ?? "Numero non ancora configurato"}</strong>
      {config && <button className="icon-button" type="button" title="Copia numero" onClick={() => void copy(config.number)}>{copied === config.number ? <Check size={16} /> : <Copy size={16} />}</button>}
      <p>{!demo ? "Caricamento configurazione" : calls.some((call) => call.outcome === "completed" && call.agent_id === config?.agent_id) ? "Chiamata ricevuta dall'agente demo" : config ? "In attesa di una chiamata di prova" : "Non configurata"}</p>
      {config && <p>Fonte: {documents.find((doc) => `document:${doc.id}` === config.source)?.label ?? "Non disponibile"}</p>}
    </section>
    {admin && demo && <section className="workspace-panel">
      <div className="panel-heading"><h2>Configurazione SIP</h2></div>
      <form className="modal-form inbound-demo-form" onSubmit={(event) => {
        event.preventDefault();
        void run("/api/inbound-demo", { method: "PUT", body: JSON.stringify(form) });
      }}>
        <label>Numero pubblico<input required type="tel" placeholder="+390444…" value={form.number} onChange={(e) => field("number", e.target.value)} /></label>
        <label>Agente demo<select required value={form.agent_id} onChange={(e) => field("agent_id", e.target.value)}><option value="">Seleziona agente</option>{agents.filter((agent) => agent.is_active).map((agent) => <option key={agent.id} value={agent.agent_id}>{agent.name}</option>)}</select></label>
        <label>Fonte PDF<select required value={form.source} onChange={(e) => field("source", e.target.value)}><option value="">Seleziona documento</option>{documents.map((doc) => <option key={doc.id} value={`document:${doc.id}`}>{doc.label}</option>)}</select></label>
        <label>Trasporto<select value={form.transport} onChange={(e) => field("transport", e.target.value)}><option value="tls">TLS · 5061</option><option value="tcp">TCP · 5060</option></select></label>
        <label>Autenticazione<select value={form.authentication} onChange={(e) => field("authentication", e.target.value)}><option value="acl">ACL / IP sorgente</option><option value="digest">SIP Digest</option></select></label>
        <button className="primary-button" disabled={busy} type="submit"><Save size={16} />Salva configurazione</button>
      </form>
      {sip && <p className="inbound-demo-sip">Destinazione SIP: <code>{sip}</code> <button className="icon-button" type="button" title="Copia destinazione SIP" onClick={() => void copy(sip)}>{copied === sip ? <Check size={16} /> : <Copy size={16} />}</button></p>}
    </section>}
    <section className="workspace-panel">
      <div className="panel-heading"><h2>Da richiamare</h2><button className="icon-button" type="button" title="Aggiorna chiamate" disabled={busy} onClick={() => void run("/api/inbound-demo")}><RefreshCw size={16} /></button></div>
      {calls.filter((call) => call.callback_status === "pending").map((call) => <div className="inbound-demo-row" key={call.conversation_id}><strong>{call.caller}</strong><span>Prioritaria · Simulata</span><button className="small-button" type="button" disabled={busy} onClick={() => void callback(call, "complete")}><Check size={15} />Segna come gestita</button></div>)}
      {!calls.some((call) => call.callback_status === "pending") && <p>Nessuna richiamata in attesa.</p>}
      <h2>Ultime chiamate</h2>
      {calls.map((call) => <div className="inbound-demo-row" key={call.conversation_id}><strong>{call.caller ?? "Numero non disponibile"}</strong><time>{new Date(call.completed_at).toLocaleString("it-IT")}</time><span>{call.outcome === "failed" ? "Fallita" : "Completata"}</span>{call.callback_status === "done" && <span>Richiamata gestita</span>}{call.caller && call.outcome === "completed" && call.callback_status === "none" && <button className="small-button" type="button" disabled={busy} onClick={() => void callback(call, "simulate")}>Simula richiamata</button>}</div>)}
      {calls.length === 0 && <p>Nessuna chiamata ricevuta.</p>}
    </section>
  </section>;
}
