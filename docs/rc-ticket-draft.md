# RC support ticket: draft (NOT SENT)

Status: draft only, written 2026-11-02. Nothing has been sent. Tanay sends it himself after review.
Contains metadata only: no API key, no prompt or reply content from NOVA, no personal data.

## Message

Hello Research Computing,

I use the RC LLM API (openai.rc.asu.edu/v1) for a personal assistant project. Before I route any personal data
through it I'd like to confirm a few things:

1. Do the model servers or any other gateway components log prompt or reply content, and if so, who can access it
   and for how long?
2. Are prompts or replies used for training, evaluation or research?
3. Is personal, non-research use within the acceptable-use terms for the LLM API?
4. What happens to my access and API keys when I graduate in May 2027? (My primary group is a Spring 2026 class
   group, and access still works today.)
5. glm-5-3 shows a web_search add-on in /v1/models. Does the gateway run it on requests that send no tools, and
   are add-on search queries or results logged anywhere?

Evidence for question 5 is below.

Thank you,
Tanay Parikh (tparikh4)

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
