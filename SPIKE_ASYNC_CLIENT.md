# Spike: async job/poll API vs. client-side input reduction for explain latency

**Author:** molty · **Date:** 2026-06-15 · **Worktree:** `claude-explain-molty-spike-async`
**Companion:** see `claude-explain-molty-spike-fast/SPIKE.md` for the production-data latency
analysis this builds on.

## TL;DR

- **The problem isn't input size, it's output decode time.** The fast-spike production data is
  unambiguous: `duration ≈ TTFT(input) + output_tokens / 55`. Input is a small, sublinear
  prefill term; the budget is spent decoding output, which sits pinned against `max_tokens`.
  ~30% of *fresh* requests already breach the ~30s API Gateway cap.
- **Spike A (async job/poll) is the only approach here that makes slow requests _succeed_ with
  zero quality loss.** It decouples completion from the 30s wall entirely. It does **not** make
  requests faster — the user still waits 20–35s — but they stop 503ing. Feasible, ~5–8 dev-days
  end-to-end, and it reuses the **existing S3 cache as the result store** (the deterministic
  cache key *is* the job id), so no new datastore is strictly required.
- **Spike B (client-side input reduction) is mostly a non-lever for latency** — same conclusion
  the fast spike reached for server-side input truncation. Two sharp findings:
  1. **Transparent directive stripping yields ~0% by default.** CE's `directives` filter
     defaults to **on**, so the asm the frontend holds is *already* free of `.cfi_*`/`.loc`/debug
     directives. It only helps (~16% measured) when the user has explicitly turned that filter
     off (e.g. `-g` debug views).
  2. **Relevance filtering to a selected line is huge (~98% measured) — but it changes what the
     feature explains.** That's a *product* change (explain-this-line vs explain-everything), and
     it only buys latency because it shrinks the **output**, not the input.
- **Recommendation:** Ship the fast-spike levers first (deadline PR #19, input caps, `max_tokens`
  + concision, Haiku-for-large). If a *guaranteed* "no 503, ever" is wanted on top of that,
  **Spike A is worth doing** as a robustness capstone. **Spike B is not worth doing for latency**;
  a scoped "explain the selected line/function" is worth doing **as a feature** (and gets latency
  as a side effect), but should be pitched and evaluated as a feature, not a perf fix.

---

## Context recap (from the fast spike)

| fact | value | source |
|---|---|---|
| API Gateway | **HTTP API v2**, hard ~30s integration cap | `infra/terraform/lambda_explain.tf:111-141` |
| Lambda | `explain`, **60s** timeout, **256 MB**, container image, **not in a VPC** | `lambda_explain.tf:21-26` |
| Latency model | `duration ≈ TTFT + output_tokens / 55` | fast-spike CloudWatch analysis |
| Output tokens | jammed at `max_tokens=1536` cap (p95=1509) | `app/prompt.yaml:1-6` |
| Fresh-request breach rate | ~30% already exceed ~30s | fast-spike |
| Existing result store | S3 `claude-explain-cache.godbolt.org`, 3-day expiry, Lambda has R/W | `lambda_explain.tf:36-37,70-108` |
| State infra available | 11 DynamoDB tables (TTL pattern proven); **no ElastiCache/Redis at all** | `infra/terraform/dynamodb.tf` |
| Frontend call | single `await fetch(POST)`, reactive (recompiles/dropdowns re-fire) | `static/panes/explain-view.ts:438-450,483-526` |
| Frontend already filters input? | **No** — sends `lastResult.asm` unfiltered | `explain-view-utils.ts:98-114` |

Important standing constraint from the team: **we just moved off Haiku onto Sonnet for quality**,
so anything that trades model quality is a last resort. Spike A's appeal is that it trades
**latency-shape and complexity**, not quality.

---

## Spike A — async job/poll API

### The API shape

```
POST /explain            body: ExplainRequest (+ "async": true)
  → 202 { "jobId": "<hash>", "status": "pending", "pollAfterMs": 2000 }
  → 200 { ...ExplainResponse, "status": "success", "cached": true }   # if already done/cached

GET  /explain/{jobId}
  → 200 { "status": "pending" }
  → 200 { ...ExplainResponse, "status": "success" }
  → 200 { "status": "error", "message": "..." }
  → 404 { } # unknown/expired job
```

The existing route already proxies `/explain/{proxy+}` (`lambda_explain.tf:120-132`), so
`GET /explain/{jobId}` needs **no new API Gateway route** — only app-level routing in FastAPI.

### Key insight: the cache key *is* the job id, and S3 *is* the result store

`generate_cache_key()` already hashes the full API payload + prompt version
(`app/cache.py:122-149`) deterministically, and successful responses are already written to S3
(`app/explain.py:42-68`). So the async flow is almost entirely **reuse**:

1. `POST` computes `cache_key`. If S3 already has it → return result inline (the common cached
   case, ~83% of traffic, is unchanged and still synchronous-fast).
2. On miss, fire an **async self-invocation** (`boto3 lambda.invoke(InvocationType='Event')`)
   carrying the request, write a tiny `pending` sentinel under
   `explain-jobs/<cache_key>.status`, and return `202 {jobId: cache_key, status: pending}`.
3. The async worker invocation runs the **existing** `explain` logic with no 30s ceiling (async
   Lambda invokes get the full 60s timeout today, extensible to 15 min) and writes the result to
   the **existing** S3 cache key. On failure it writes an `error` sentinel.
4. `GET /explain/{jobId}` reads S3: result object → success; error sentinel → error; neither →
   pending.

Benefits of riding the cache key:
- **Free dedup:** concurrent identical requests collapse to one job.
- **No new datastore required.** DynamoDB is available and would be marginally cleaner for the
  small status sentinels (atomic, native TTL — `events-connections`/`CompilerRouting` prove the
  pattern), but it is **not on the critical path**. S3 with a short-TTL prefix is enough for a
  spike/v1. Decision point below.

### Lambda execution model — decision

Three options, in increasing complexity:

| option | how | pros | cons |
|---|---|---|---|
| **A1: self async-invoke** (recommended) | same container; `POST` does `lambda.invoke(Event)` of itself with a non-HTTP event; handler detects event shape and runs explain logic directly (bypassing Mangum) | one deployable, reuses all logic, no new infra besides `lambda:InvokeFunction` self-perm | must branch handler on event type; async-invoke retries (2×) need idempotency (cache key gives it) |
| A2: two Lambdas (submit + worker) | separate worker function from same image | clean separation, independent concurrency/timeout tuning | second function + ECR wiring + IAM in infra |
| A3: SQS + worker | `POST` enqueues, worker Lambda consumes | natural backpressure, DLQ for failures | most infra (queue, event-source mapping, DLQ); overkill for ~5% |

**Recommendation: A1.** It keeps the whole thing inside the existing single container/route and
leans on the deterministic-cache idempotency that already exists. A2 is the clean follow-up if
concurrency isolation becomes a concern.

### Frontend impact

The frontend is already `async/await` and **reactive** (`explain-view.ts:483-526`; it re-fires on
recompile and dropdown changes). Concrete changes:

- Replace the single `await this.fetchFromAPI(payload)` with: POST → if `202`, poll
  `GET /explain/{jobId}` with backoff (e.g. 1s→2s→3s, cap ~40s) until terminal.
- **Cancellation matters:** because the view re-fires on every recompile, an in-flight poll loop
  must be abortable (`AbortController` + a generation counter) so a stale job's result doesn't
  overwrite a newer one. This is the main net-new complexity on the client.
- Existing `showLoading()/showSuccess()/showError()` UI is reusable; can surface elapsed time.
- Existing client-side LRU cache keys off the request and still works (store on terminal success).

It is **practical** — no architectural blocker — but it is real work and adds a polling-state
machine to a pane that currently has none.

### Cost / complexity vs. a ~5% error rate

- **Infra cost:** negligible (a handful of extra S3 ops/req, or pennies of DynamoDB on-demand).
- **Dev effort:** backend ~3–4 d (event-shape branch, status sentinels, poll route, idempotency,
  tests), frontend ~2–3 d (poll loop + cancellation + tests), infra ~0.5–1 d (self-invoke IAM,
  optional jobs table). **~5–8 dev-days total.**
- **Proportionality:** This is a larger lift than the fast-spike one-liners for a 5% problem.
  Its unique value is that it is the **only** option that removes the 30s wall *without* touching
  model/quality or truncating output. Frame it as the **robustness capstone** after the
  cheaper levers, or as the right answer if product wants "never 503, even on huge inputs."

### Feasibility / effort / latency

- **Feasibility:** High. No streaming, no stack migration, no VPC, reuses cache+key+S3.
- **Effort:** ~5–8 dev-days.
- **Latency improvement:** *Wall-clock per request: none* (still 20–35s of decode). *Success
  rate: the ~5% (and the ~30% of fresh requests) that 503 today all complete.* It converts
  "fails at 30s" into "succeeds at 35s via poll."
- **Recommendation:** **Worth doing as a follow-on capstone**, not as the first move. Pair with
  the fast-spike levers — those cut the *duration*; async removes the *cliff*.

---

## Spike B — client-side input reduction

### What the frontend sends today

`buildExplainRequest()` (`explain-view-utils.ts:98-114`) sends `context.lastResult.asm`
**completely unfiltered** — no trimming, no directive stripping. Each line is a
`ParsedAsmResultLine` carrying `source: {file, line}` (`asmresult.interfaces.ts:19-26`), i.e. the
**source→asm mapping already exists** and already drives line highlighting
(`compiler.ts:3361-3426` `onPanesLinkLine`: `asmLine.source.line === lineNumber`). So relevance
filtering is mechanically trivial — the data is right there.

### The decisive caveat: latency is decode-bound, so trimming *input* barely helps

This is the same wall the fast spike hit for server-side input truncation. `duration ≈ TTFT +
output/55`; input only feeds the sublinear TTFT term. **Cutting input tokens does not move the
decode budget**, which is where the 30s goes. The *only* way a client-side reduction helps
latency is if it makes the model produce **less output** — and that only happens when you reduce
the *scope of what is explained*, not when you strip noise from the same scope.

### Prototype results (`prototype/filterAssemblyForExplain.ts`, `prototype/harness*.mjs`)

Synthetic but realistic output (3 functions, ~465–621 asm lines, ~13.9k input tokens):

| reduction | scenario | lines | tokens | reduction | latency effect |
|---|---|---:|---:|---:|---|
| `stripExplainNoise` | **default filters (directives ON)** | 465→465 | 13905→13905 | **0.0%** | none |
| `stripExplainNoise` | directives OFF (`-g` view) | 621→459 | 8944→7483 | **16.3%** | ~none (TTFT only) |
| `filterAssemblyForExplain(line)` | single selected source line + context | 465→9 | 13905→237 | **98.3%** | **real** (shrinks output scope) |

Reading the table:

1. **`stripExplainNoise` is ~0% in the default case** because CE's `directives` filter defaults to
   **true** (confirmed: `lib/mcp/tools/compile.ts:66` "default: true"; url-tests serialise
   `directives:!t`). The asm the frontend holds is already stripped. It only recovers ~16% in the
   minority directives-off case, and even then it's TTFT-only — negligible latency.
2. **`filterAssemblyForExplain` is enormous (~98% for one line; less for a whole-function range)**,
   *and* it actually moves latency — but only because the model now explains a sliver of code and
   thus emits far less output. **This is a feature change**, not a transparent optimisation: the
   user gets "what does *this line* do" instead of "explain the whole output."

### Feasibility / effort / latency

- **`stripExplainNoise` (transparent):** trivial (~0.5 d incl. tests, drop into
  `explain-view-utils.ts`). **But latency improvement ≈ 0** in the default case. **Not worth
  shipping as a perf fix.** Mild cost/robustness benefit for directives-off; the fast-spike's
  server-side char caps already cover the robustness angle more reliably.
- **`filterAssemblyForExplain` (scoped explain):** ~3–5 d as a real feature (UI to choose
  line/function scope, wire the existing selection, decide default scope, prompt tweak so the
  model knows it's seeing a slice, eval for quality). **Latency improvement: large** for scoped
  requests (less output) — but it's a different product, not the current "explain everything."
- **Recommendation:** **Do not pursue Spike B as a latency fix.** If "explain the selected
  line/function" is independently desirable as a UX (it plausibly is — it's faster, cheaper, and
  more focused), pitch it on those merits; latency reduction comes free with it. The transparent
  stripper is not worth the maintenance.

---

## Side-by-side recommendation

| | Spike A: async job/poll | Spike B: client input reduction |
|---|---|---|
| Removes the 30s 503 cliff? | **Yes, fully** | No (transparent) / only via scope change |
| Quality cost | **None** | None (transparent) / changes scope |
| Per-request wall-clock | unchanged (~20–35s) | unchanged (transparent) / faster only if scoped |
| Effort | ~5–8 dev-days | ~0.5 d (nil benefit) / ~3–5 d (as a feature) |
| New infra | self-invoke IAM (+ optional jobs table) | none |
| Verdict | **Worth doing as robustness capstone** | **Not a latency lever; revisit only as a feature** |

**Overall sequence:** (1) fast-spike levers — deadline PR #19, input char caps, `max_tokens`≈1280
+ concision nudge, Haiku-for-large — these cut *duration* cheaply. (2) **Spike A** if a hard
"never 503" guarantee is wanted regardless of input/output size. (3) Treat "explain selected
line/function" (Spike B's relevance filter) as a **feature** on the roadmap, evaluated for UX and
quality, with latency as a welcome side effect — not as the fix for this problem.

---

## Artifacts in this worktree

- `prototype/filterAssemblyForExplain.ts` — typed prototype (`stripExplainNoise` +
  `filterAssemblyForExplain`), shaped to drop into `static/panes/explain-view-utils.ts`.
- `prototype/filter.mjs`, `prototype/harness.mjs`, `prototype/harness2.mjs` — runnable
  measurement harness producing the reduction numbers above (`node harness.mjs`).
