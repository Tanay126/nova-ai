# Alexa setup (one time, about 20 minutes)

NOVA on the Echo Dot: talk and memory through the same agent as web chat. Runs on your Mac; $0.

## 1. Tailscale Funnel (the public HTTPS address)
1. Install Tailscale on the Mac and sign in.
2. In the Tailscale admin console, enable **HTTPS certificates** and allow **Funnel** for this machine (the first
   `tailscale funnel` command links you to the exact setting if it's off).
3. Note your address: `https://<mac-name>.<tailnet>.ts.net`. It has a publicly trusted certificate.

Only the Alexa port is ever funnelled. Never run `tailscale funnel 8000`: that's chat, history and the memory page.

## 2. The skill
1. Go to developer.amazon.com/alexa/console/ask and choose **Create Skill**. Name: `NOVA`, type **Custom**,
   backend **Provision your own**, template **Start from scratch**.
2. **Interaction Model → JSON Editor:** paste `alexa/skill-package/interactionModels/custom/en-US.json` and choose
   **Build**. If the one-word invocation `nova` is refused, use `nova assistant`.
3. **Endpoint:** choose HTTPS, enter `https://<mac-name>.<tailnet>.ts.net/alexa`, and pick *"My development endpoint
   has a certificate from a trusted certificate authority"*.
4. Copy the **Skill ID** (`amzn1.ask.skill...`).
5. **Test tab:** set testing to **Development**. The skill now works on every Echo signed in to your Amazon account.

## 3. NOVA
In `.env`:
```
ALEXA_ENABLED=1
ALEXA_SKILL_ID=amzn1.ask.skill....
ALEXA_ALLOWED_USER_IDS=
```
Then:
```bash
uv run python -m app.serve
tailscale funnel --bg 8001
```
Say "Alexa, open Nova". It answers "NOVA isn't set up for this Alexa account", and the terminal logs
`Alexa user not on ALEXA_ALLOWED_USER_IDS: amzn1.ask.account...`. Paste that id into `ALEXA_ALLOWED_USER_IDS`,
restart, and talk.

## Using it
- "Alexa, open Nova", then just keep talking. The mic stays open for a few seconds after each reply.
- One-shot: "Alexa, ask Nova what I told you about my sister."
- Slow answer: NOVA says "On it.", and if it runs past about 6.5 s it tells you to ask "what did you find".
- Calendar, email or anything sensitive is never read aloud, because spoken replies pass through Amazon. It tells
  you to check the web chat instead.

## Checks
- `curl -s -X POST https://<mac-name>.<tailnet>.ts.net/chat` gives 404 (the public port has only `/alexa`).
- `curl -s -X POST https://<mac-name>.<tailnet>.ts.net/alexa -d '{}'` gives 400 (no Amazon signature).
