# Demo inbound

The Demo inbound menu uses the existing Centralino Entrata permission.
Only admins can change the tenant's demo number, dedicated agent, PDF or SIP settings.
No SIP credentials are stored in CP Agents.

1. In ElevenAgents, import the assigned public number using **From SIP Trunk**
   and associate a dedicated agent. Set the inbound ACL or Digest credentials
   there, matching the configuration agreed with the gateway administrator.
2. Register that agent under CP Agents' agent configuration but do not use it
   as an operational default. In **Demo inbound**, select the agent and PDF and
   save the number, transport and authentication. Send the displayed SIP URI to
   the gateway administrator to route only the demo number.
3. Configure the agent's server-side tool **searchKnowledge** as
   `POST /api/tools/inbound-demo/search-knowledge` on the public webhook host.
   Use the existing tenant webhook secret as the `X-JK-Automa-Key` header and
   pass `agent_id` as a constant equal to the demo agent ID. The body must
   include `query`; `limit` is optional. Do not copy a secret into the prompt.
4. Enable the ElevenLabs transcription post-call webhook using the existing
   `/api/webhooks/elevenlabs/post-call` URL and configure its signing secret
   in CP Agents. Call the number from a mobile phone, ask about the PDF, hang
   up, then refresh **Ultime chiamate** once ElevenLabs has processed the call.

**Simula richiamata** creates a labeled queue entry from a completed call with
a known caller number. It does not dial, transfer calls or contact a CRM.
The SIP trunk, operator timeout and any voice prompts are not provisioned by
saving the CP Agents form.
