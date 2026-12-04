# Demo inbound

The Demo inbound menu uses the existing Centralino Entrata permission.
Only admins can change the tenant's demo number, dedicated agent, knowledge scope or SIP settings.
No SIP credentials are stored in CP Agents.

1. In ElevenAgents, import the assigned public number using **From SIP Trunk**
   and associate a dedicated agent. Set the inbound ACL or Digest credentials
   there, matching the configuration agreed with the gateway administrator.
2. Register that agent under CP Agents' agent configuration but do not use it
   as an operational default. In **Demo inbound**, select the agent and knowledge scope and
   save the number, transport and authentication. Send the displayed SIP URI to
   the gateway administrator to route only the demo number.
3. Configure the agent's server-side tool **searchKnowledge** as
   `POST /api/tools/inbound-demo/search-knowledge` on the public webhook host.
   Use the existing tenant webhook secret as the `X-JK-Automa-Key` header and
   pass `agent_id` as a constant equal to the demo agent ID. The body must
   include `query`; `limit` is optional. Do not copy a secret into the prompt.
   To keep the chosen scope fixed for an individual call, add optional string
   `conversation_id` as a dynamic variable with value `system__conversation_id`.
   Without it, the tool uses the current demo setting. The search scope can be a
   document, module, area or explicitly all sources in the tenant.
4. Enable the ElevenLabs transcription post-call webhook using the existing
   `/api/webhooks/elevenlabs/post-call` URL and configure its signing secret
   in CP Agents. Call the number from a mobile phone, ask about the PDF, hang
   up, then refresh **Ultime chiamate** once ElevenLabs has processed the call.

**Simula richiamata** creates a labeled queue entry from a completed call with
a known caller number. It does not dial, transfer calls or contact a CRM.
Admins can also enable **Operatori occupati (simulazione)** to enqueue completed
calls with a caller number and a transcript automatically when their post-call
webhook is received. This setting does not change the live call.
Transcripts are available on individual call rows for post-call webhooks received
after the update; previously stored rows are not backfilled.
The SIP trunk, operator timeout and any voice prompts are not provisioned by
saving the CP Agents form.

## Caller greeting

1. Add a test contact under **Rubrica demo**, with their first name and phone
   number in E.164 format (for example `+393331234567`).
2. In ElevenLabs enable the conversation initiation webhook **for the demo
   agent only**. Configure it to POST to
   `https://<public-webhook-host>/api/tools/inbound-demo/initiation` with
   `X-JK-Automa-Key` set to the tenant's tool webhook secret. Enable the
   **First message** override. Keep the usual generic first message.
   Do not change the workspace default or the post-call webhook.
3. Call the demo number from the saved mobile, then from an unlisted mobile.
   The introduction should use the first name only for the matching number.
   The agent preview does not invoke the initiation webhook.

Caller ID must be available in the initiation payload. It is not proof of
identity: use only demo contacts and never use this lookup to authorize access
or disclose account details. Test the public webhook before enabling it, as
an unavailable initiation webhook can prevent calls from starting.
