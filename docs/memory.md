# Agent memory

Agent memory gives every agent in a workspace one memory it shares, whatever
model or harness it runs on. An agent searches it before work someone may have
done before, and proposes what it learns. A consolidator decides what is kept,
so the memory improves with use without any one agent overwriting it.

Memory is off by default, for the deployment and for every workspace. Nothing an
agent writes is readable at rest: every entry, proposal and embedding is sealed
under a data key of its workspace.

## Turn it on

1. Turn it on for the deployment and name the embedding model, then restart:

   ```yaml
   memory_enabled: true
   memory_embedding_model: openai:text-embedding-3-small
   # Optional: a model that decides what a proposal does to memory.
   memory_consolidation_model: openai:gpt-4.1-mini
   ```

   Memory seals with the deployment's content key, as trace content does: set
   `OTARI_SECRET_KEY`, or `trace_content_key_backend` and its KMS key. Without a
   key, memory stores nothing.

2. Turn it on for the organization. Its owners and admins set one switch for
   every workspace of it; with it off, memory runs in none of them, whatever
   their own switches say, and nothing is deleted:

   ```bash
   curl -X PUT "$OTARI_URL/api/v1/organizations/me/memory" \
     -H "Authorization: Bearer $OTARI_MASTER_KEY" -H "Content-Type: application/json" \
     -d '{"enabled": true}'
   ```

3. Turn it on for a workspace. An organization owner or admin, or an owner or
   admin of the workspace, sets its switches:

   ```bash
   curl -X PUT "$OTARI_URL/api/v1/workspaces/$WORKSPACE_ID/memory" \
     -H "Authorization: Bearer $OTARI_MASTER_KEY" -H "Content-Type: application/json" \
     -d '{"enabled": true, "workspace_scope_enabled": true, "write_policy": "auto"}'
   ```

   | Switch | What it does |
   | --- | --- |
   | `enabled` | Memory on: each member's agents keep and recall entries of their own. |
   | `workspace_scope_enabled` | The memory every member's agents share. |
   | `write_policy` | `auto` keeps what the consolidator decides; `review`, the default, holds every shared proposal for an admin. |
   | `hide_external` | Leave entries resting on a web page, a fetched file or a third-party tool out of what members search. |
   | `retention_days` | Days an unused entry is kept. Unset keeps the deployment's `memory_retention_days`. |
   | `tombstone_days` | Days a forgotten entry keeps the same fact, proposed again, from coming back without an admin (1 to 3650, 90 by default). See [Forgetting](#forgetting). |

   `GET` on the same path shows the switches and how many entries the workspace
   holds. Turning memory off stops it at once and deletes nothing; `DELETE`
   on the same path erases everything, data keys included.

## Connect an agent

An agent reaches memory as an MCP server. Its API key needs memory's scopes:
`memory:read` to search and read, and `memory:write` as well to propose, confirm, flag or
forget. A key created without naming its scopes gets both; a key made before
memory had them holds neither until they are added to it. A member's role still
applies on top: a workspace viewer changes nothing, whatever its key holds.

### As an MCP server

Memory is an MCP server at `/api/v1/memory/mcp`, reached with the API key of a
member of the workspace. The key decides the workspace and the member; no tool
argument can name either. A key that names no member of its workspace, such as
a service key, is refused.

For Claude Code:

```bash
claude mcp add --transport http otari-memory "$OTARI_URL/api/v1/memory/mcp" \
  --header "Authorization: Bearer $OTARI_API_KEY"
```

Any MCP client that speaks Streamable HTTP connects the same way. The server is
stateless and answers each request in its response, so it offers no stream to
open with `GET`.

### How memory ranks

`memory_search` ranks by two lanes and fuses them.

- **Similarity**: the cosine of each entry's embedding with the query's. It finds what an entry is about, and misses an exact name: an
  embedding model reads `svc_ledger_rotation` as a few common pieces.
- **Words**: [BM25](https://en.wikipedia.org/wiki/Okapi_BM25) (k1 1.2, b 0.75)
  over each entry's words. A code name counts twice, split into its words
  (`deploy_api` is `deploy` and `api`, `getUserById` is `get`, `user` and `id`)
  and whole, so an entry naming it outranks one that only uses its words.
  How common a word is, and the entries' mean length, are counted over the
  entries the member may recall, nothing else.

The two lanes' ranks are fused by
[Reciprocal Rank Fusion](https://dl.acm.org/doi/10.1145/1571941.1572114), and
an entry sharing a name with the query gains a boost:

```
fused = 1/(60 + rank by similarity) + 1/(60 + rank by words) + boost / 61
boost = min(1, sum of w(name) over the names both write)
w(name) = 1 / (1 + 0.5 (n - 1)^2), n = the entries that write the name
score = fused / (3/61)     (0 to 1)
```

- A name is what is written as code would be: snake_case, camelCase,
  kebab-case, a dotted name, a path (and its last part), a ticket such as
  `OTARI-1234`, a version, `#123`; at least four characters, case ignored.
- The weight `w` is the popularity penalty: a name one entry writes weighs 1,
  two 0.67, three 0.33, five 0.11, ten 0.02. A name every entry repeats, such
  as the repository's own, stops telling entries apart.
- A full boost is worth what first place in a third lane would be, so a rare
  name decides between entries that are otherwise close, and never alone
  outweighs both lanes.
- `memory_search` orders by `score` times confidence, and reports that as an
  entry's `relevance`. It is relative to the other results of the same search,
  so the best one always scores well; read it as an order, not as how alike an
  entry is.
- Each process that ranks reads the candidates' texts to count their words,
  once, and holds the counts beside the embeddings (see
  [Data protection](#data-protection)). A cold workspace of 5,000 entries of
  250 characters takes about 0.1 seconds to count and 7 MB to hold; at the
  2,000-character limit, 0.6 seconds and 44 MB. Scoring a query then takes
  under 15 milliseconds.
- Where the words lane fails, or takes over a second, the search is ranked by
  similarity alone, and
  `gateway_memory_lexical_fallbacks_total` counts it. Counts made past the
  second are still kept for the next search. `memory_lexical_search: false`
  turns the lane off.
- The one-second budget for the words lane is a starting value, not yet measured
  on real workspaces.
  `gateway_memory_lexical_fallbacks_total` and the `lexical` stage of
  `gateway_memory_recall_stage_seconds` show whether the budget is right.

Why counts in each process and not an index in the database: entry text is
sealed, so PostgreSQL cannot index it. The alternative, a "blind index" of
each word keyed with a workspace secret, would let the database match words it
cannot read, but it would show anyone who reads the database which entries
share a word and how often each word occurs, which frequency analysis turns
back into the common words; it would need a secret that outlives the data
keys, which rotate every 30 days, and a row per word of every entry. Counting
in the process that already opens a workspace's embeddings reveals nothing new
to the database, costs a few megabytes per workspace, and needs no migration.
Each replica counts on its own, as it opens embeddings on its own; entries are
never changed in place, so replicas never disagree on an entry's words.

## The tools

| Tool | What it does |
| --- | --- |
| `memory_search` | The entries that best match a query, by meaning and by the names it writes, each with its kind, scope, trust level, confidence, age and `observed_on` date. It narrows by `kind` and by when an entry was recorded (`since`, `until`). |
| `memory_get` | One entry, with the versions it replaced, each with its `observed_on` date. |
| `memory_propose` | Offers one fact, decision or procedure. It is a proposal until the consolidator decides on it. |
| `memory_confirm` | Says an entry held up in use, which raises its confidence. Only an entry's current version takes it. |
| `memory_flag` | Says an entry is wrong, stale, a duplicate or unsafe, which lowers its confidence. Only an entry's current version takes it. |
| `memory_forget` | Deletes an entry and every version it replaced, and keeps it from coming back unreviewed. Its author, its owner or a workspace manager may. See [Forgetting](#forgetting). |

A workspace viewer can search and read, and changes nothing. An entry in the
member scope is its owner's alone: no other member, and no admin, recalls it.

`memory_search` takes, besides `query` and `limit` (1 to 10, 5 by default):

| Argument | What it keeps |
| --- | --- |
| `kind` | Entries of one kind (`"fact"`), or of several (`["fact", "decision"]`). |
| `since` | Entries recorded at or after this time: ISO 8601, a date alone (`2026-01-31`) being its midnight, and a time without a zone read as UTC. |
| `until` | Entries recorded at or before this time, read as `since` is. |

A filter narrows what is listed before it is ranked, so a search still returns
up to `limit` of what is left. An entry is recorded when its version is: an
updated entry counts from its update. `since` after `until`, an unknown kind or
any other argument is refused, and the agent is told which.

### Dates

The consolidator never rewrites what an agent proposed, so a relative date in a
proposal stays relative for good. The tools ask agents to write absolute dates,
such as "yesterday (2026-11-26)", and every entry carries the UTC date its
evidence was observed, `observed_on`: when an agent proposed it, not when the
consolidator kept it. A reader interprets what relative wording is left against
that date.

## How a proposal becomes memory

1. **Screening.** A proposal carrying a credential, a private key, an email
   address or a card number is refused before anything is stored, and the agent
   is told which kind it carried, never the match.
2. **Organization guardrails.** The consolidator runs the guardrails the
   organization mandates for the proposal's workspace over its text, before
   anything else is done with it, as they run over a request's input: the
   mandates for every workspace or for this one, if enabled and set to check
   memory, each with its own endpoint, `mode` and `on_unavailable`. See
   [Mandate a guardrail](configure-guardrails.md#mandate-a-guardrail).
   - A mandate checks memory unless its **Also check what agents save to agent
     memory** box is cleared (`applies_to_memory: false`). Clear it for a check
     that misreads memory notes: a prompt-injection model can take a procedure
     such as "notify Lucía before acting" for an instruction to the model.
   - A `block` mandate that flags the proposal refuses it: it never becomes an
     entry, is never embedded, and waits for an admin with the reason
     `guardrail`; a member's own proposal is discarded instead (see
     [Review](#review)).
   - A `monitor` mandate that flags it is logged by profile, and the proposal
     goes on.
   - A mandate that fails closed and cannot be run, or gives no verdict, leaves
     the proposal for a later pass; after five it waits for an admin with the
     reason `guardrail_unavailable`. One set to `on_unavailable: monitor` lets
     it go on unchecked, as it would a request.
   - Where nothing is mandated for the workspace, no guardrail is called.
3. **Comparison.** The consolidator embeds the proposal and compares it with the
   nearest entries of its scope, and with what its scope forgot: one alike
   enough to a forgotten entry waits for an admin, or is dropped (see
   [Forgetting](#forgetting)).
4. **Decision.** The consolidation model answers with one decision and nothing
   else: add, update (a new version of an entry), no change, or conflict. What
   is stored is the proposal's own text, so an instruction hidden in a proposal
   has nothing to write. Without a consolidation model, a proposal nearly the
   same as an entry is a no change, and anything else is added.
   - The model is given room to think (1,024 tokens) and asked for a JSON
     object, so a reasoning model answers too. An answer with no decision is
     asked again on a later pass, and counts toward the five below.
   - An update or a no change stands only where the proposal is at least 0.85
     alike to that entry; below, the proposal is added beside it. A model, a
     small one most, takes two notes that share a name or a place for one:
     adding the proposal costs a little room, while replacing or dropping what
     should have stayed apart loses it from recall.
   - The model is told the date each entry's evidence, and the proposal's, was
     observed, to read relative words by and to judge which is newer.
   - Older evidence never replaces newer. Proposals from many agents are decided
     in batches, and one that failed a pass is decided after those behind it, so
     they do not always arrive in the order they were observed. An update by a
     proposal observed before the entry it would replace waits for an admin
     (`older_than_target`); a member's own leaves their newer entry as it is.
   - A no change by another member is their confirmation of the entry, as if
     they had called `memory_confirm` (see [Confidence](#confidence)).
5. **Review.** Some shared proposals wait for an admin instead; see
   [Review](#review).

### Review

A shared proposal waits for an admin, with a reason, when:

| Reason | Why it waits |
| --- | --- |
| `policy` | The workspace's `write_policy` is `review`, which holds every shared proposal. |
| `conflict` | The consolidation model found it contradicts an entry. |
| `higher_trust` | An agent's update to an entry an admin reviewed. |
| `guardrail` | A `block` mandate of the organization flagged it. |
| `guardrail_unavailable` | A mandate that fails closed could not run, five passes running. |
| `model` | The embedding or consolidation model failed, five passes running. |
| `forgotten` | It is the same as an entry the workspace forgot, within `tombstone_days`. |
| `older_than_target` | It would replace an entry with evidence observed before that entry's. |

The review queue lists what waits, oldest first: the proposal's text, why it
waits, who proposed it and when, and, for a conflict or a change to a reviewed
entry, the entry it would change. Its organization's owners and admins, and the
workspace's, settle it, the same people who change its switches. Over the API,
with a dashboard session or the master key:

```
GET  /api/v1/workspaces/{workspace_id}/memory/review
POST /api/v1/workspaces/{workspace_id}/memory/review/{proposal_id}/approve
POST /api/v1/workspaces/{workspace_id}/memory/review/{proposal_id}/discard
```

- **Approve** vouches for it. It goes back to the consolidator as `reviewed`,
  and the next pass keeps it without holding it again for the review policy or
  a guardrail. It is still screened for credentials and personal data, which no
  approval lets in. Approving a forgotten fact lets it back, and lifts what kept
  it out. Approving a conflict, a change to a reviewed entry, or older evidence,
  means the proposal wins: it replaces that entry as its next version,
  the old one kept in its history, without the model being asked again. Where
  that entry changed meanwhile, the proposal is decided afresh, and a new
  conflict waits again.
- **Discard** deletes it. It cannot be undone; an agent can propose it again.

A proposal nobody settles is deleted with the rest, after
`memory_proposal_max_age_hours`.

**A member's own memory never waits for an admin**, since no admin reads it.
The consolidator settles a member-scope proposal itself:

- One a `block` mandate flags, or that a model or a mandate could not decide in
  five passes, is discarded.
- One that contradicts an entry of the same member replaces it as its next
  version, where the two are alike enough to replace (0.85): the member is the
  authority over their own memory, and their newer word wins. Less alike, it is
  added beside it.
- One resting on less trusted ground than the entry it would change, an
  outside source updating what the member's agent wrote, is added beside it.
- One observed before the entry it would replace is dropped, and the newer entry
  kept.
- One the same as an entry the member forgot is dropped.

### Forgetting

`memory_forget` deletes an entry and every version it replaced, and keeps a
tombstone of each version: its embedding, sealed under the same data key as
the entry, and never its text. Forgetting therefore needs no new key and does
not wait on the key source. For the workspace's `tombstone_days` (90 by default)
a proposal alike enough to one is not kept silently, whichever agent proposes
it:

- A shared one at least `memory_forgotten_similarity` alike (0.9) waits for an
  admin with the reason `forgotten`. Approving it lets the fact back and lifts
  the tombstone; discarding it leaves the tombstone.
- A member's own at least `memory_forgotten_member_similarity` alike (0.95) is
  dropped: the member who forgot it is the authority over their memory. The
  floor is stricter because nobody reviews a member's memory to catch a new
  fact dropped by mistake.

Both values are on the embedding model's own scale, so measure them against
the model you set in `memory_embedding_model`.

Under the `review` write policy a shared proposal is embedded first when its
scope has tombstones, so the admin sees `forgotten` rather than `policy`. If the
embedding model cannot answer, the proposal waits for an admin as `policy` at
once; approving it checks the tombstones again before anything is stored.

Each scope is compared only with its own tombstones, so a member's forgotten
fact never holds back the shared memory or another member's. A tombstone is
deleted once it expires, and with everything else when the workspace's memory is
erased.

### Choosing a consolidation model

How often a model takes the right decision, on 34 proposals whose right
decision is known: new notes that share a name or a place with an entry, newer
versions of one, the same note reworded, and contradictions. A wrong
replacement is an update or no change where the proposal should have been kept
apart, the mistake that loses something from recall.

| Model | Right | Right, with the 0.85 guard | Wrong replacements, with the guard |
| --- | --- | --- | --- |
| `deepseek-v4.1-flash` | 34 | 34 | 0 |
| `gpt-oss-120b` | 34 | 34 | 0 |
| `qwen2.5:7b` | 27 | 29 | 1 |
| `qwen2.5:3b` | 20 | 24 | 2 |

A deployment that runs its own model should run one of 7B or more: a 3B model
errs often, and while the guard keeps most of its errors from losing anything,
what it marks as a conflict waits for an admin. The embedding model was
`nomic-embed-text`.

### Confidence

Search ranks entries by their fused score (see
[How memory ranks](#how-memory-ranks)) times their confidence.
Confidence starts at 0.5, rises by 0.1 for each member who confirms an entry
and falls by 0.15 for each who flags it, the rules of
[cq](https://github.com/mozilla-ai/cq). A member counts once per entry, and an
entry three members flag leaves recall until an admin looks at it.

A member whose agent proposes what an entry already says, a no change, confirms
it, as `memory_confirm` would. The member is the unit, not the agent or the
model: one person running five agents on five models confirms an entry once, an
entry's own author never confirms it, and a member who flagged an entry keeps
their flag.

## Data protection

- **Sealed at rest.** Text and embeddings are sealed with AES-256-GCM under a
  data key of the workspace, made and opened by the deployment's content key.
  Each value is bound to its workspace, scope, owner and row, so a value copied
  anywhere else opens as nothing.
- **Fenced by workspace.** On PostgreSQL the memory tables are under forced
  row-level security keyed on the workspace, beside each query's own workspace
  filter. SQLite has no row-level security; there the filter and the sealing are
  the bound.
- **Retention.** An entry or version nobody has used for the retention period is
  deleted, a retired entry at once, a proposal after
  `memory_proposal_max_age_hours`, a read record after
  `memory_read_retention_days`, and a tombstone once it expires. A data key that
  seals nothing any more is deleted too, so what was deleted opens from no
  backup; the key that seals a tombstone is kept until the tombstone expires.
- **Deletion.** Deleting a member deletes their own entries and tombstones, and
  clears them as author of the shared entries. Deleting a workspace deletes its memory.
- **Opened in a process.** Each gateway process holds the workspace data keys it
  opened, and, with `memory_recall_cache` on (the default), the entry embeddings
  a search opened, so a search opens only those it has not yet. With
  `memory_lexical_search` on (the default), it holds beside them each entry's
  words and how often each occurs: never the text in order, but most of what it
  says, so treat it as the text. Both are held for ten minutes from when they
  were opened, however often they are used, under one cap. Which entries a member may read is read from
  the database on every search, so an entry retired, flagged or deleted is never
  handed over from what is held. Erasing a workspace drops what the process that
  erased it holds; other processes hold its embeddings and words until they
  expire, and hand over none of them. Off, every entry is opened on every search: plaintext
  lives no longer than a request.
- **Checked by the organization's guardrails.** What the organization mandates
  on requests also checks every proposal before it is kept, so a prompt
  injection its mandates refuse on a request is not handed to other members
  through memory. The proposal's text is sent to each mandate's guardrails
  service, or checked in the gateway for a guardrail the organization defined,
  as a request's input is.
- **Usage, no content.** Each embedding and consolidation call is recorded as
  usage of its workspace, outside any budget. Logs, traces and metrics carry ids
  and counts, never what an agent wrote. A proposal a guardrail refused or flagged is
  logged by its id and the guardrail's profile.

## Settings

| Setting | Default | Purpose |
| --- | --- | --- |
| `memory_enabled` | `false` | Offer memory. Startup setting. |
| `memory_embedding_model` | unset | The one model every entry and search is embedded with. |
| `memory_consolidation_model` | unset | The model that decides what a proposal does to memory. |
| `memory_recall_cache` | `true` | Hold the embeddings a search opens, and each entry's word counts, ten minutes each, in each process. See [Data protection](#data-protection). |
| `memory_lexical_search` | `true` | Rank by words and names as well as by similarity. See [How memory ranks](#how-memory-ranks). Off, nothing but embeddings is opened to rank. |
| `memory_max_entries_per_workspace` | `5000` | Active entries one workspace holds; past it, the least used is retired. |
| `memory_entry_max_length` | `2000` | Longest proposal, in characters. |
| `memory_forgotten_similarity` | `0.9` | How alike a shared proposal must be to a forgotten entry to wait for an admin. On the embedding model's scale. See [Forgetting](#forgetting). |
| `memory_forgotten_member_similarity` | `0.95` | How alike a member's own proposal must be to an entry they forgot to be dropped. Never below `memory_forgotten_similarity`. |
| `memory_retention_days` | `180` | Days an unused entry or version is kept. |
| `memory_proposal_max_age_hours` | `24` | Hours a proposal is kept, decided or not. |
| `memory_read_retention_days` | `365` | Days a read record is kept. |
| `memory_key_rotation_days` | `30` | Days one workspace data key seals new entries. |
