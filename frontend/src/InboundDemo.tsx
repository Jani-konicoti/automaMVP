import { useEffect, useState } from "react";
import { Check, Copy, FileText, Pencil, PhoneIncoming, RefreshCw, Save, Settings, Trash2, Users } from "lucide-react";
import { AuthUser, ElevenLabsAgent, KnowledgeTree, request } from "./api";

type Config = { number: string; agent_id: string; source: string; transport: string; authentication: string; auto_callback?: number };
type Call = { conversation_id: string; agent_id: string; caller: string | null; outcome: string; completed_at: string; callback_status: string; has_transcript: number };
type Contact = { name: string; phone: string };
type Demo = { config: Config | null; calls: Call[]; contacts: Contact[] };
const empty: Config = { number: "", agent_id: "", source: "", transport: "tls", authentication: "acl" };
const callTime = (call: Call) => new Date(call.completed_at).toLocaleString("it-IT");

function CallTranscript({ id }: { id: string }) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    request<{ transcript: string }>(`/api/inbound-demo/calls/${encodeURIComponent(id)}/transcript`)
      .then((result) => { if (active) setText(result.transcript); })
      .catch(() => { if (active) setError("Trascrizione non disponibile. Riprova."); });
    return () => { active = false; };
  }, [id]);
  return <div className="inbound-demo-transcript" aria-live="polite">
    {error || (text === null ? "Caricamento trascrizione..." : text || "Nessuna trascrizione disponibile.")}
  </div>;
}

export function InboundDemo({ user, agents, tree }: { user: AuthUser; agents: ElevenLabsAgent[]; tree: KnowledgeTree }) {
  const [demo, setDemo] = useState<Demo | null>(null);
  const [form, setForm] = useState(empty);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState("");
  const [openTranscript, setOpenTranscript] = useState<string | null>(null);
  const [contact, setContact] = useState<Contact>({ name: "", phone: "" });
  const admin = user.role !== "user";
  useEffect(() => {
    let active = true;
    request<Demo>("/api/inbound-demo").then((value) => {
      if (active) { setDemo(value); setForm(value.config ?? empty); }
    }).catch((err) => { if (active) setError(err.message); });
    return () => { active = false; };
  }, []);
  useEffect(() => {
    if (!demo || busy) return;
    let active = true;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible")
        void request<Demo>("/api/inbound-demo").then((value) => { if (active) setDemo(value); }).catch(() => {});
    }, 5000);
    return () => { active = false; window.clearInterval(timer); };
  }, [Boolean(demo), busy]);
  const run = async (path: string, options?: RequestInit) => {
    setBusy(true);
    setError("");
    try { setDemo(await request<Demo>(path, options)); return true; }
    catch (err) { setError(err instanceof Error ? err.message : "Operazione non riuscita"); return false; }
    finally { setBusy(false); }
  };
  const copy = async (value: string) => {
    try { await navigator.clipboard.writeText(value); setCopied(value); }
    catch { setError("Copia non disponibile: seleziona il testo."); }
  };
  const config = demo?.config;
  const calls = demo?.calls ?? [];
  const pending = calls.filter((call) => call.callback_status === "pending");
  const history = [...calls].sort((a, b) => b.completed_at.localeCompare(a.completed_at));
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
    <section className="workspace-panel inbound-demo-summary">
      <div className="panel-heading"><h2>Numero demo</h2><PhoneIncoming size={20} /></div>
      <strong className="inbound-demo-number">{config?.number ?? "Numero non ancora configurato"}</strong>
      {config && <button className="icon-button" type="button" title="Copia numero" onClick={() => void copy(config.number)}>{copied === config.number ? <Check size={16} /> : <Copy size={16} />}</button>}
      <p>{!demo ? "Caricamento configurazione" : calls.some((call) => call.outcome === "completed" && call.agent_id === config?.agent_id) ? "Chiamata ricevuta dall'agente demo" : config ? "In attesa di una chiamata di prova" : "Non configurata"}</p>
      {config && <p>Fonte: {documents.find((doc) => `document:${doc.id}` === config.source)?.label ?? "Non disponibile"}</p>}
      {config && <label className="inbound-demo-scenario">
        <input type="checkbox" checked={Boolean(config.auto_callback)} disabled={!admin || busy}
          onChange={(event) => void run(`/api/inbound-demo/scenario?auto_callback=${event.target.checked}`, { method: "PUT" })} />
        <span>Operatori occupati (simulazione)</span>
      </label>}
    </section>
    {admin && demo && <details className="workspace-panel inbound-demo-settings">
      <summary><Settings size={17} />Configurazione SIP</summary>
      <form className="modal-form inbound-demo-form" onSubmit={(event) => {
        event.preventDefault();
        void run("/api/inbound-demo", { method: "PUT", body: JSON.stringify(form) });
      }}>
        <label>Numero pubblico<input required type="tel" placeholder="+390444…" value={form.number} onChange={(e) => field("number", e.target.value)} /></label>
        <label>Agente demo<select required value={form.agent_id} onChange={(e) => field("agent_id", e.target.value)}><option value="">Seleziona agente</option>{agents.map((agent) => <option key={agent.id} value={agent.agent_id}>{agent.name}</option>)}</select></label>
        <label>Fonte PDF<select required value={form.source} onChange={(e) => field("source", e.target.value)}><option value="">Seleziona documento</option>{documents.map((doc) => <option key={doc.id} value={`document:${doc.id}`}>{doc.label}</option>)}</select></label>
        <label>Trasporto<select value={form.transport} onChange={(e) => field("transport", e.target.value)}><option value="tls">TLS · 5061</option><option value="tcp">TCP · 5060</option></select></label>
        <label>Autenticazione<select value={form.authentication} onChange={(e) => field("authentication", e.target.value)}><option value="acl">ACL / IP sorgente</option><option value="digest">SIP Digest</option></select></label>
        <button className="primary-button" disabled={busy} type="submit"><Save size={16} />Salva configurazione</button>
      </form>
      {sip && <p className="inbound-demo-sip">Destinazione SIP: <code>{sip}</code> <button className="icon-button" type="button" title="Copia destinazione SIP" onClick={() => void copy(sip)}>{copied === sip ? <Check size={16} /> : <Copy size={16} />}</button></p>}
    </details>}
    {admin && demo && <details className="workspace-panel inbound-demo-settings">
      <summary><Users size={17} />Rubrica demo ({demo.contacts.length})</summary>
      <form className="modal-form inbound-demo-form" onSubmit={(event) => {
        event.preventDefault();
        void run("/api/inbound-demo/contacts", {
          method: "PUT", body: JSON.stringify({ name: contact.name.trim(), phone: contact.phone.trim() }),
        }).then((saved) => { if (saved) setContact({ name: "", phone: "" }); });
      }}>
        <label>Nome<input required maxLength={80} value={contact.name} onChange={(e) => setContact({ ...contact, name: e.target.value })} /></label>
        <label>Cellulare<input required type="tel" placeholder="+393331234567" pattern="\+[1-9][0-9]{6,14}" value={contact.phone} onChange={(e) => setContact({ ...contact, phone: e.target.value })} /></label>
        <button className="primary-button" disabled={busy} type="submit"><Save size={16} />Salva contatto</button>
      </form>
      {demo.contacts.map((item) => <div className="inbound-demo-row" key={item.phone}>
        <strong>{item.name}</strong><span>{item.phone}</span>
        <div className="inbound-demo-actions">
          <button type="button" className="icon-button" disabled={busy} title="Modifica nome" onClick={() => setContact(item)}><Pencil size={15} /></button>
          <button type="button" className="icon-button danger" disabled={busy} title="Elimina contatto" onClick={() => {
            if (window.confirm(`Eliminare ${item.name} dalla rubrica demo?`))
              void run(`/api/inbound-demo/contacts/${encodeURIComponent(item.phone)}`, { method: "DELETE" });
          }}><Trash2 size={15} /></button>
        </div>
      </div>)}
      {demo.contacts.length === 0 && <p>Nessun contatto in rubrica.</p>}
    </details>}
    <section className="workspace-panel">
      <div className="panel-heading"><h2>Da richiamare</h2><button className="icon-button" type="button" title="Aggiorna chiamate" disabled={busy} onClick={() => void run("/api/inbound-demo")}><RefreshCw size={16} /></button></div>
      {pending.map((call) => <div className="inbound-demo-row" key={call.conversation_id}><strong>{call.caller}</strong><time>{callTime(call)}</time><span>Prioritaria · Simulata</span><button className="small-button" type="button" disabled={busy} onClick={() => void callback(call, "complete")}><Check size={15} />Segna come gestita</button></div>)}
      {pending.length === 0 && <p>Nessuna richiamata in attesa.</p>}
    </section>
    <section className="workspace-panel">
      <h2>Ultime chiamate</h2>
      {history.map((call) => <article key={call.conversation_id}>
        <div className="inbound-demo-row">
          <strong>{call.caller ?? "Numero non disponibile"}</strong><time>{callTime(call)}</time>
          <span>{call.outcome === "failed" ? "Fallita" : "Completata"}</span>
          {call.callback_status === "done" && <span>Richiamata gestita</span>}
          {call.callback_status === "pending" && <span>Da richiamare</span>}
          <div className="inbound-demo-actions">
            {call.caller && call.outcome === "completed" && call.callback_status === "none" && <button className="small-button" type="button" disabled={busy} onClick={() => void callback(call, "simulate")}>Simula richiamata</button>}
            <button className="small-button" type="button" disabled={!call.has_transcript} aria-expanded={openTranscript === call.conversation_id}
              title={call.has_transcript ? undefined : "Trascrizione non disponibile"}
              onClick={() => setOpenTranscript((current) => current === call.conversation_id ? null : call.conversation_id)}>
              <FileText size={15} />{openTranscript === call.conversation_id ? "Chiudi trascrizione" : "Trascrizione"}
            </button>
          </div>
        </div>
        {openTranscript === call.conversation_id && <CallTranscript key={call.conversation_id} id={call.conversation_id} />}
      </article>)}
      {calls.length === 0 && <p>Nessuna chiamata ricevuta.</p>}
    </section>
  </section>;
}
