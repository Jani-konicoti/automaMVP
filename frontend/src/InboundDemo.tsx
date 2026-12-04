import { type ReactNode, useEffect, useState } from "react";
import { Activity, Check, Copy, FileText, Pencil, PhoneIncoming, PhoneOutgoing, RefreshCw, Save, Settings, Trash2, Users } from "lucide-react";
import { AuthUser, ElevenLabsAgent, request } from "./api";

type Config = { number: string; agent_id: string; source: string; transport: string; authentication: string; auto_callback?: number };
type Call = { conversation_id: string; agent_id: string; caller: string | null; outcome: string; completed_at: string; callback_status: string; has_transcript: number; history_hidden: number };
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

export function InboundDemo({ user, agents, renderSourcePicker, describeSource }: {
  user: AuthUser;
  agents: ElevenLabsAgent[];
  renderSourcePicker: (props: { selectedSource: string | null | undefined; disabled: boolean; onChange: (scope: string | null) => void }) => ReactNode;
  describeSource: (scope: string | null) => string | null;
}) {
  const [demo, setDemo] = useState<Demo | null>(null);
  const [form, setForm] = useState(empty);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState("");
  const [openTranscript, setOpenTranscript] = useState<string | null>(null);
  const [view, setView] = useState<"activity" | "settings">("activity");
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
  const history = calls.filter((call) => !call.history_hidden).sort((a, b) => b.completed_at.localeCompare(a.completed_at));
  const clear = async (target: "history" | "callbacks") => {
    const message = target === "history"
      ? "Nascondere le chiamate dalla vista Ultime chiamate? Le richiamate in attesa restano in lista."
      : "Segnare tutte le richiamate in attesa come gestite? Lo storico resta invariato.";
    if (!window.confirm(message)) return;
    if (await run(`/api/inbound-demo/clear/${target}`, { method: "POST" }) && target === "history") setOpenTranscript(null);
  };
  const contacts = demo?.contacts ?? [];
  const field = (key: keyof Config, value: string) => setForm((current) => ({ ...current, [key]: value }));
  const port = config?.transport === "tls" ? 5061 : 5060;
  const sip = config && `sip:${config.number}@sip.rtc.elevenlabs.io:${port};transport=${config.transport}`;
  const callback = (call: Call, action: "simulate" | "complete") =>
    run(`/api/inbound-demo/calls/${encodeURIComponent(call.conversation_id)}/callback/${action}`, { method: "PUT" });
  const verified = calls.some((call) => call.outcome === "completed" && call.agent_id === config?.agent_id);
  const source = config ? describeSource(config.source === "all" ? null : config.source) : null;
  const callerName = (call: Call) => contacts.find((item) => item.phone === call.caller)?.name;

  return <section className="inbound-demo">
    {error && <p className="error-banner" role="alert">{error}</p>}
    <section className="inbound-demo-summary">
      <div className="inbound-demo-line">
        <span className="inbound-demo-line-icon"><PhoneIncoming size={23} /></span>
        <div>
          <h2>Numero demo</h2>
          <div className="inbound-demo-number-row">
            <strong className="inbound-demo-number">{config?.number ?? "Non configurato"}</strong>
            {config && <button className="icon-button" type="button" title="Copia numero" aria-label="Copia numero" onClick={() => void copy(config.number)}>{copied === config.number ? <Check size={16} /> : <Copy size={16} />}</button>}
          </div>
          <span className={`inbound-demo-badge${verified ? " success" : ""}`}>{!demo ? "Caricamento" : verified ? "Chiamata di prova ricevuta" : config ? "In attesa di una chiamata" : "Da configurare"}</span>
        </div>
      </div>
      {config && <div className="inbound-demo-meta">
        <div className="inbound-demo-source"><FileText size={17} /><div><span>Fonte attiva</span><strong>{source ?? "Non disponibile"}</strong></div></div>
        <label className="inbound-demo-scenario">
          <input type="checkbox" role="switch" checked={Boolean(config.auto_callback)} disabled={!admin || busy}
            onChange={(event) => void run(`/api/inbound-demo/scenario?auto_callback=${event.target.checked}`, { method: "PUT" })} />
          <span>Operatori occupati <small>Simulazione</small></span>
        </label>
      </div>}
    </section>
    <nav className="inbound-demo-nav" aria-label="Viste Demo inbound">
      <button type="button" aria-pressed={view === "activity"} onClick={() => setView("activity")}><Activity size={17} /> Attivita</button>
      {admin && <button type="button" aria-pressed={view === "settings"} onClick={() => setView("settings")}><Settings size={17} /> Impostazioni</button>}
      {view === "activity" && <button className="icon-button inbound-demo-refresh" type="button" title="Aggiorna chiamate" aria-label="Aggiorna chiamate" disabled={busy} onClick={() => void run("/api/inbound-demo")}><RefreshCw size={17} /></button>}
    </nav>
    {admin && demo && view === "settings" && <div className="inbound-demo-admin"><section className="inbound-demo-settings">
      <h2><Settings size={17} />Configurazione SIP</h2>
      <form className="modal-form inbound-demo-form" onSubmit={(event) => {
        event.preventDefault();
        void run("/api/inbound-demo", { method: "PUT", body: JSON.stringify(form) });
      }}>
        <label>Numero pubblico<input required type="tel" placeholder="+390444…" value={form.number} onChange={(e) => field("number", e.target.value)} /></label>
        <label>Agente demo<select required value={form.agent_id} onChange={(e) => field("agent_id", e.target.value)}><option value="">Seleziona agente</option>{agents.map((agent) => <option key={agent.id} value={agent.agent_id}>{agent.name}</option>)}</select></label>
        <div className="inbound-demo-source-field">
          <span>Ambito della conoscenza</span>
          {renderSourcePicker({
            selectedSource: form.source === "all" ? null : form.source || undefined,
            disabled: busy,
            onChange: (scope) => field("source", scope ?? "all"),
          })}
        </div>
        <label>Trasporto<select value={form.transport} onChange={(e) => field("transport", e.target.value)}><option value="tls">TLS · 5061</option><option value="tcp">TCP · 5060</option></select></label>
        <label>Autenticazione<select value={form.authentication} onChange={(e) => field("authentication", e.target.value)}><option value="acl">ACL / IP sorgente</option><option value="digest">SIP Digest</option></select></label>
        <button className="primary-button" disabled={busy || !form.source} type="submit"><Save size={16} />Salva configurazione</button>
      </form>
      {sip && <p className="inbound-demo-sip">Destinazione SIP: <code>{sip}</code> <button className="icon-button" type="button" title="Copia destinazione SIP" onClick={() => void copy(sip)}>{copied === sip ? <Check size={16} /> : <Copy size={16} />}</button></p>}
    </section>
    <section className="inbound-demo-settings">
      <h2><Users size={17} />Rubrica demo <span className="inbound-demo-badge">{contacts.length}</span></h2>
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
      {contacts.map((item) => <div className="inbound-demo-row" key={item.phone}>
        <strong>{item.name}</strong><span>{item.phone}</span>
        <div className="inbound-demo-actions">
          <button type="button" className="icon-button" disabled={busy} title="Modifica nome" onClick={() => setContact(item)}><Pencil size={15} /></button>
          <button type="button" className="icon-button danger" disabled={busy} title="Elimina contatto" onClick={() => {
            if (window.confirm(`Eliminare ${item.name} dalla rubrica demo?`))
              void run(`/api/inbound-demo/contacts/${encodeURIComponent(item.phone)}`, { method: "DELETE" });
          }}><Trash2 size={15} /></button>
        </div>
      </div>)}
      {contacts.length === 0 && <p>Nessun contatto in rubrica.</p>}
    </section></div>}
    {view === "activity" && <div className="inbound-demo-activity">
    <section className="inbound-demo-history">
      <header className="inbound-demo-section-heading"><h2>Ultime chiamate</h2><span className="inbound-demo-badge">{history.length}</span>
        {admin && <button className="icon-button danger inbound-demo-clear" type="button" title="Pulisci storico" aria-label="Pulisci storico" disabled={busy || history.length === 0} onClick={() => void clear("history")}><Trash2 size={16} /></button>}
      </header>
      {history.length > 0 && <div className="inbound-demo-call-row inbound-demo-columns" aria-hidden="true"><span>Chiamante</span><span>Data e ora</span><span>Esito</span><span>Azioni</span></div>}
      {history.map((call) => <article key={call.conversation_id}>
        <div className="inbound-demo-call-row">
          <div className="inbound-demo-caller"><strong>{callerName(call) ?? call.caller ?? "Numero non disponibile"}</strong>{callerName(call) && <small>{call.caller}</small>}</div>
          <time dateTime={call.completed_at}>{callTime(call)}</time>
          <div className="inbound-demo-outcome">
            <span className={`inbound-demo-badge ${call.outcome === "failed" ? "failed" : "success"}`}>{call.outcome === "failed" ? "Fallita" : "Completata"}</span>
            {call.callback_status === "done" && <small>Richiamata gestita</small>}
            {call.callback_status === "pending" && <small>Da richiamare</small>}
          </div>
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
      {history.length === 0 && <div className="inbound-demo-empty"><PhoneIncoming size={22} />{demo ? "Nessuna chiamata nello storico." : "Caricamento chiamate..."}</div>}
    </section>
    <section className="inbound-demo-queue">
      <header className="inbound-demo-section-heading"><h2>Da richiamare</h2><span className="inbound-demo-badge priority">{pending.length}</span>
        {admin && <button className="icon-button danger inbound-demo-clear" type="button" title="Svuota richiamate" aria-label="Svuota richiamate" disabled={busy || pending.length === 0} onClick={() => void clear("callbacks")}><Trash2 size={16} /></button>}
      </header>
      {pending.map((call) => <article className="inbound-demo-queue-item" key={call.conversation_id}>
        <div><strong>{callerName(call) ?? call.caller}</strong><time dateTime={call.completed_at}>{callTime(call)}</time></div>
        <span className="inbound-demo-badge priority">Prioritaria · Simulata</span>
        <button className="small-button" type="button" disabled={busy} onClick={() => void callback(call, "complete")}><Check size={15} />Segna come gestita</button>
      </article>)}
      {pending.length === 0 && <div className="inbound-demo-empty"><PhoneOutgoing size={22} />Nessuna richiamata in attesa.</div>}
    </section>
    </div>}
  </section>;
}
