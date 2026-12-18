# Presentazione CP AGENTS in iframe

URL della vista dedicata:

```text
https://demo.centropaghe.it/presentazione-cpeople?parentOrigin=https%3A%2F%2Fplugin.example.it
```

`parentOrigin` deve contenere l'origine esatta della pagina che ospita il plugin.
La vista utilizza sempre il tenant principale (`tenant_id = 1`); le credenziali devono appartenere al tenant principale oppure a un superadmin.

## Incorporamento

```html
<iframe
  src="https://demo.centropaghe.it/presentazione-cpeople?parentOrigin=https%3A%2F%2Fplugin.example.it"
  allow="microphone"
  title="Presentazione CP AGENTS"
></iframe>
```

Nel server CP AGENTS, `IFRAME_ANCESTORS` deve autorizzare l'origine del plugin:

```dotenv
IFRAME_ANCESTORS='self' https://plugin.example.it
COOKIE_SAMESITE=none
COOKIE_SECURE=true
```

## Eventi

L'iframe invia gli eventi con `window.parent.postMessage`:

```js
{
  source: "cp-agent",
  type: "cp-agent:presentation-state",
  state: "idle" | "logged-in" | "pdf-selected" | "active",
  knowledgeSource: "document:12",
  knowledgeSourceLabel: "Manuale CPeople.pdf"
}
```

`knowledgeSource` e `knowledgeSourceLabel` sono presenti dopo la selezione della fonte.
Quando la presentazione termina, lo stato torna a `pdf-selected`.

Esempio di ricezione nel plugin:

```js
const cpAgentOrigin = "https://demo.centropaghe.it";

window.addEventListener("message", (event) => {
  if (event.origin !== cpAgentOrigin) return;
  if (event.data?.source !== "cp-agent") return;
  if (event.data?.type !== "cp-agent:presentation-state") return;

  const { state, knowledgeSource, knowledgeSourceLabel } = event.data;
  // Aggiornare il modale del plugin in base allo stato ricevuto.
});
```
## Accesso da Paghe Web

Su una rete protetta, Paghe Web puo aprire `/presentazione-paghe?username=maria%40cpweb.it`.
CP Agents crea o riusa un utente gestito nel tenant principale, senza password
utilizzabile. Lo username attribuisce gli utilizzi, ma non verifica l'identita.
Un account ordinario con lo stesso username non viene riutilizzato.

- Prima di abilitare la funzione, limitare l'accesso a CP Agents (compreso
  `/api/auth/paghe`) alla rete autorizzata. L'allowlist degli iframe non e un
  controllo di accesso per le richieste dirette.
- Impostare `PAGHE_AUTO_LOGIN=true` in `.env.production`. Viene usato lo stesso
  agente di presentazione gia configurato nel tenant principale. Il selettore
  e la ricerca del client sono limitati a Paghe e Note cliente e Circolari; eventuali fonti
  native dell'agente ElevenLabs restano configurate come prima.
- Mantenere le impostazioni del cookie richieste per l'iframe. Il nome utente
  e un parametro dichiarato: non usare i log come prova dell'identita.
