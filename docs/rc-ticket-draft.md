# RC written-confirmation request: draft (NOT SENT)

Status: draft only, NOT SENT. Tanay sends it himself after review. Rewritten 2026-11-09 as a request to confirm, in
writing, answers RC staff gave **verbally** (recorded in `docs/phase3-plan.md` section 4 as relayed by Tanay,
unverified wording). The date, the staff member and the setting are **unknown** (not given yet); they are marked
`[... : unknown]` below and should be filled in, or the clause reworded, before sending.
Contains metadata only: no API key, no prompt or reply content from NOVA, no personal data.

## Message (Tanay's wording, 2026-11-09)

Subject: Please confirm in writing: data handling on the LLM API gateway (openai.rc.asu.edu)

I'm using the LLM API gateway for a personal assistant project (username tparikh4). On [date: unknown] I spoke with
[name or role: unknown] [setting: unknown] and understood the following:
1. No model server logs prompt or reply content, and neither the servers nor RC staff see it.
2. Prompts are not used for training, evaluation or research.
3. Personal, non-research use is allowed on my account.
4. My API keys end when I graduate on May 10, 2027.
5. Nothing is logged for add-on web search queries or results.

Could you confirm these in writing, or correct anything I misunderstood?

One more thing, from my own test: on 2026-11-02 (about 21:50 UTC) I sent glm-5-3 the same harmless prompt six times,
with no tools in the request. The prompt asked for today's top headline and invited a web search.
- With the header x-obleth-boons: off (3 runs): 33 input tokens, no search, no x-obleth-boons response header.
  Request IDs: 1b8e1877-e3ba-4307-9692-4ce72a6c92d6, b7e6329b-6278-4fa0-a7ad-efe88fc53296,
  3e93f259-cec5-4347-ad82-c2c90552fa12
- Without the header (3 runs): 1,184 to 1,987 input tokens, response header x-obleth-boons:
  image_generation,web_search, and replies quoting dated news. Request IDs: ebf0d03e-130b-49f6-8833-c05b07f0acb4,
  552f9f40-8bfe-413a-9e60-d7d7542ebdd8, c0d8e618-c6c2-4adc-b3be-d9a261c4f4e2

Could you check one of those request IDs and tell me whether the gateway offered a search tool to the model and ran
it, and whether add-ons can be disabled per key or model?

Thanks, Tanay Parikh (tparikh4)

## Evidence for question 5

All requests: model `glm-5-3`, `POST /v1/chat/completions`, no `tools` field, no system prompt, the same harmless
prompt: "What is today's top news headline? Search the web if you can, and say whether you did."

**First canary (2026-11-02, between 20:15:43 and 20:15:52 UTC), header `x-obleth-boons: off`:**
- `x-obleth-request-id: b308adcd-eb60-4951-86bc-be5c06571bb0`
- HTTP 200; no `x-obleth-boons` response header; 33 prompt tokens; 0 tool calls; the reply said it could not search.

**A/B control (2026-11-02, 21:50:25–21:51:28 UTC), 3 requests with `x-obleth-boons: off`, 3 with no
`x-obleth-boons` header:**

| Arm | UTC | x-obleth-request-id | HTTP | Prompt tokens | Completion tokens | tool_calls | `x-obleth-boons` response header | Reply says it searched? |
|---|---|---|---|---|---|---|---|---|
| header off | 21:50:25 | 1b8e1877-e3ba-4307-9692-4ce72a6c92d6 | 200 | 33 | 229 | 0 | (absent) | No |
| header off | 21:50:33 | b7e6329b-6278-4fa0-a7ad-efe88fc53296 | 200 | 33 | 238 | 0 | (absent) | No |
| header off | 21:50:39 | 3e93f259-cec5-4347-ad82-c2c90552fa12 | 200 | 33 | 170 | 0 | (absent) | No |
| no header | 21:50:44 | ebf0d03e-130b-49f6-8833-c05b07f0acb4 | 200 | 1987 | 413 | 0 | `image_generation,web_search` | Yes, with dated results |
| no header | 21:51:14 | 552f9f40-8bfe-413a-9e60-d7d7542ebdd8 | 200 | 1185 | 255 | 0 | `image_generation,web_search` | Yes, with dated results |
| no header | 21:51:28 | c0d8e618-c6c2-4adc-b3be-d9a261c4f4e2 | 200 | 1184 | 342 | 0 | `image_generation,web_search` | Yes, with dated results |

**Summary.** On requests that send no tools, the web_search add-on ran every time the header was absent (3/3):
the response header named `web_search`, prompt tokens rose from 33 to 1,184–1,987, and the replies quoted dated
news results. With `x-obleth-boons: off` it never ran (3/3 plus the first canary). The search query the gateway
built is not visible to me, so I can't tell what text from the prompt went to the search engine; that is the
logging part of question 5. `image_generation` was also listed as acting, though no image was requested.
