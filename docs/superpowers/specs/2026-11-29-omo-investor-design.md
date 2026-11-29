# Investor Omo: a second omo that researches, scores and holds

Status: approved by the operator, 2026-11-29. Paper only.

## Why

Today's omo is a fast tape trader. It decides in about 45 s from prefetched evidence, its model has no tools, and only 8 of its last 50 candidates got any web result (cycles 793–800). It saw STX (Stoxes, BSC) early at about $250K market cap on 2026-11-27 and called it a "real name". It passed anyway because the host's 1 h gate needs buyers to lead the hour, and its search for "STX" returned Stacks and office chairs. STX peaked about 10x later that day and is still about 4x. The operator wants omo to understand *why* a coin is bought and to hold exceptional projects like an owner, not just trade the tape (operator brief, 2026-11-29, sections 1–7).

## What

Two omos, each with its own paper book:

- **Fast omo** (existing `office-omo-pipeline`, book `omo-1`). It stays as it is, except that it can read Investor omo's thesis files as evidence.
- **Investor omo** (new). It researches interesting coins in depth, decides for itself what kind each one is, keeps a living thesis per coin, and buys and holds in its own paper book (`omo-invest`).

## Goals

1. **Classify without being told.** Investor omo decides for each researched coin whether it's technology, narrative, meme, purely speculative, or unknown. The decision must come with evidence. Nobody tags coins by hand.
2. **Research in depth.** Cover the site, docs, whitepaper, roadmap and GitHub; the product (open it and test it where possible); the team and their track record; originality; what is live versus what is promised; tokenomics and value capture; adoption; comparable projects past and present, including ones outside crypto.
3. **Read the smart money.** Read the FOMO theses of the relevant successful traders holding the coin. For each, establish why they hold it, whether short or long term, whether independent evidence backs them, whether their conviction is rising or falling, and whether several traders reached the view independently or are echoing one source. Investor omo may disagree with any of them. (Operator stated 2026-11-29 that they hold written FOMO permission for automated thesis reads.)
4. **Keep a living thesis for every coin it holds or seriously considers.** Fields:
   - why we're in
   - what it could become
   - evidence, with a source link for each item
   - open questions
   - milestones and catalysts, with dates where known
   - bear, base and bull cases
   - a conviction score from 0 to 100 or `unknown`, with a dated history of every change and the reason for it
   - what would strengthen the thesis
   - what would invalidate it

   Every claim is labelled proven, in progress, expected, or speculative.
5. **Holding mindset for exceptional projects.** Price moves alone are not exit reasons. A position is cut or closed when the thesis breaks: development stalls, promises are repeatedly broken, the tech fails, a credible competitor wins, the token stops capturing value, fraud appears, the valuation is beyond even a realistic bull case, or portfolio exposure becomes too large.
6. **Trade or invest, by evidence.** For speculative coins Investor omo may decline them or trade them short-term. It switches posture when the evidence changes, and says so.
7. **Seek evidence against itself.** Every thesis revision includes at least one search for contradicting evidence.

## Non-goals

- Changing fast omo's speed, gates or exits.
- Real money, keys or wallets.
- Real trading, or using the operator's FOMO account or wallet to trade.

## Anti-goals (failure even if it works)

- A high score built on hype: large theoretical upside with little evidence must not score high.
- Rejecting early-stage projects just because their potential isn't realized yet.
- Selling a thesis-intact position because of a dip, a round-number gain, or other traders selling.
- Copying a trader's thesis instead of checking it.
- Search results for the wrong token: anything matched by ticker alone, like STX → Stacks.

## Approaches considered

- **A. Research track feeding fast omo, no trading of its own.** Rejected by the operator: they want the researcher to trade.
- **B. Put all the research into fast omo's look.** Rejected: the research stays shallow, and fast looks slow down.
- **C. Separate research seat with its own book.** Picked (operator, 2026-11-29: "2 omo", "own book, let it trade").

## How (decided)

- **Investor omo is a seat, not a pipeline instance.** It needs tools: web search, browsing to open and test products, GitHub reads and RPC reads. Office seats have these behind the existing sandbox and egress denylist. The fast pipeline's model has no tools. *(Alpha's call.)*
- **It runs on a GPT model** (operator, 2026-11-29), through the same Codex-SDK seat runtime as `seat_judge_gpt.json`: account `codex-main`, model `gpt-6.2-sol`, pinned Codex binary hashes. No API key and no per-call spend. Usage counts against the `codex-main` quota, which the Codex implementer in the build crew also uses.
- **Book `omo-invest`.** It has its own `book_policy_omo_invest.json`, the same fill model (`office-ps-paper-v1`) and the same danger rug rails as `omo-1`. It has no take-profit, stop, trail, time limit or catastrophe backstop. The only exits are conviction-loss sells from thesis reviews (see Operator decisions 1–2).
- **Thesis files live in the existing per-coin dossier store** (`omo_dossiers`), or a sibling table keyed by network and mint. Every revision is appended, never overwritten, so the score history is real. *(Alpha's call; the builder picks the table shape.)*
- **Fast omo reads Investor omo's current thesis for a candidate** as one more evidence block. It does not change fast omo's gates.
- **Search binds to the exact chain and mint.** Queries use the project name, site and contract, never the ticker alone. Results that can't be tied to the mint are marked unverified.
- **Held reviews.** Investor omo reviews each held position on a schedule and on events: a milestone date, a big price move, a thesis-trader exit. Each review appends a thesis revision.

- **Orders go through the existing ticket path.** Investor omo asks for an exact chain/mint/pool ticket through the same `candidate_tickets` evaluation fast omo's exact tickets use. It buys only on a fresh hard-filter PASS under the same gates and the 120 s sheet age, so the order rails don't change. A coin with no fresh PASS is not bought; Investor can retry later. *(Alpha's call.)*
- **Held positions are marked by the existing recorder.** The tick recorder (`office-j7-ticks`) already marks open orders from their own pool. Reviews fire on a schedule, on milestone dates, and on mark moves the recorder sees. Thesis reviews take no extra GeckoTerminal reads unless the research itself needs a chart. Those reads use the lowest `gt_shared` priority. *(Alpha's call.)*
- **Quota.** Investor omo gets a `wakes_per_hour` cap and gives way first when `codex-main` runs short. *(Alpha's call; the builder proposes the number.)*
- **The STX replay is a fixture.** It's built from evidence already stored in omo cycle 633 (2026-11-27 13:55 UTC) plus web pages dated before that time. No live search, so no hindsight. *(Alpha's call.)*

## Acceptance cases (each produces source lineage, class and posture, score or `unknown`, the thesis change and falsifier, and the expected hold decision)

1. A convincing clone with a mismatched mint: rejected as unverified.
2. A working product whose token captures no value: low score, despite the product.
3. A promising project with missing proof: mid or `unknown` score, with open questions listed.
4. Several traders echoing one claim: counted as one source, not several.
5. A held position whose price falls before a milestone is missed: held, with the price drop noted as not a thesis break.
6. A held position whose milestone is missed and team goes silent: cut or closed, with the reason.
7. Replay of STX at 2026-11-27 13:55 UTC: the name search finds Stoxes, the Binance claim is checked or marked unverified, and hihi33's thesis is weighed.

## Constraints

- Paper only. Never read or print secrets.
- Third-party paces stand. GeckoTerminal only through `desk/gt_shared` (it is already near its limit: about 6 sent per minute with 429s). Never bypass a 429 or a quota stop.
- Any change to order rails, gates, sizing or the fill model, and every `run/config/` edit, needs the operator's approval. Back up first.
- Fast omo stays on `claude-main`. Investor omo uses `codex-main` (GPT), so it doesn't compete with fast omo, but it does share quota with the build crew's Codex.

## Operator decisions (2026-11-29)

1. **Money:** $100 per buy. No position cap, no daily loss limit, no per-coin cap ("let him play"). The danger rug rails (blacklist, minimum exit liquidity, sell round-trip cost) still apply. They are safety checks, not money limits.
2. **No catastrophe backstop and no price-based exit on `omo-invest`.** Investor omo sells only when it loses conviction. These count as losing it:
   - the respected top holders and traders it tracks fully exit;
   - a core claim turns out to be a lie;
   - a promised milestone never happens.

   A bad price alone is never a reason to sell.
3. **Chart shape only nudges conviction** a little up or down. Investor omo is looking for moonshots, not scalps. Investor orders are not subject to fast omo's seller-led 1 h gate. Fast omo keeps its own gates unchanged; there is no override in either direction.
4. **It runs all the time, like fast omo.** Wakes come from:
   - new candidates;
   - **buys and sells by the tech-specialist traders.** Every sell is investigated as de-risking versus evacuating. J7 already records buys, sells and theses for followed traders;
   - held-position reviews.

   A `wakes_per_hour` cap still protects the shared `codex-main` quota.
5. **FOMO permission covers everything,** including thesis, post and market/price data. Provider paces and 429 stops still apply.
6. **No real trading.** The operator asked whether omos could trade through the operator's FOMO account or wallet. No: Office is paper-only, with no keys or wallets in seats. A read-only watch of the wallet's public holdings would be possible as a signal.

## Settled after review

- **Tech-specialist list:** Investor omo builds and maintains its own list of respected traders from their track records on tech calls (operator, 2026-11-29). Its reasons for adding or dropping a trader are logged. Changing who J7 follows in `run/config/j7_traders.json` is still a config edit that needs the operator's OK, so Investor omo proposes those additions through `request()`.

## Revision 2 decisions (2026-11-29, after an external adversarial review)

- Evidence is host-recorded receipts only (source, trusted retrieval time, content hash, bounded extract, binding to the exact chain and mint). Independence comes from receipt provenance, not from the model.
- Theses are persistent claims (labelled, receipt-backed, with a review-by time) plus milestones with preserved original deadlines. Expired critical claims become uncertain and queue a review.
- Conviction comes from a 12-dimension assessment and 9 research modules; "no value capture caps conviction" stays, the 2-source hype cap goes.
- Buying needs an explicit decision bound to the latest thesis revision, a numeric conviction, a posture (`trade`, `invest`, or `add` with its own reason) and an idempotency key. The fresh 120 s PASS ticket is fetched inside the buy; research never needs one.
- **Operator:** trade from day one (paper). **Operator:** a respected trader's exit queues an investigation; it never authorizes a sell by itself.
- Work runs from a persistent prioritized queue (P0 fraud … P5 routine). No automatic write-off on `omo-invest`; positions show priced / stale_price / unpriced (needs a filler change, operator OK pending).
- Fast omo gets the investor block in shadow mode first. Four frozen replay cases, including STX, run against the real seat before go-live.
