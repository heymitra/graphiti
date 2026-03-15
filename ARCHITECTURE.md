# Graphiti — Complete Architecture Documentation

Graphiti is a **temporal knowledge graph** library. Every fact is stored as a graph edge that records *when* it became true and *when* it stopped being true. Newer information does not overwrite older facts — it supersedes them. The full history of the world is always preserved.

---

## 1. Graph Schema

Graphiti uses three distinct node types and several edge types living in Neo4j (or FalkorDB / Kuzu / Neptune).

### Node Types

| Node Label | Key Fields | Purpose |
|---|---|---|
| [EpisodicNode](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#307-482) | [name](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#500-528), `source`, `source_description`, `content`, `valid_at`, `created_at`, `entity_edges[]` | A raw input chunk ("episode") — e.g. a document, a message, a JSON blob. Acts as the provenance record. |
| [EntityNode](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#484-664) | [name](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#500-528), [group_id](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#796-842), `labels[]`, [summary](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/prompts/extract_nodes.py#250-275), `attributes{}`, `created_at` | A real-world entity extracted from episodes (person, place, organisation, concept). Deduplicated across episodes. |
| [CommunityNode](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#666-842) | [name](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#500-528), [summary](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/prompts/extract_nodes.py#250-275) | Automatically grouped cluster of related entities (optional feature). |

### Edge Types

| Relationship | Source → Target | Key Fields | Purpose |
|---|---|---|---|
| `RELATES_TO` ([EntityEdge](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#263-565)) | Entity → Entity | [name](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#500-528) (predicate), [fact](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#295-329), `valid_at`, `invalid_at`, `expired_at`, `episodes[]` | The core knowledge: *"Mitra LIVES_IN Turin"*. Carries temporal bounds. |
| `MENTIONS` ([EpisodicEdge](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#143-261)) | Episodic → Entity | `created_at` | Link from the raw episode to every entity extracted from it. |
| `HAS_EPISODE` | Saga → Episodic | `created_at` | Groups episodes into a named saga/thread. |
| `NEXT_EPISODE` | Episodic → Episodic | `created_at` | Chains episodes in a saga chronologically. |
| `IS_DUPLICATE_OF` | Entity → Entity | — | Recorded when two entity nodes are found to refer to the same real-world object. |

The temporal truthfulness of a fact is encoded in two fields on [EntityEdge](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#263-565):

- **`valid_at`** — when this fact became true (the event timestamp in the real world)
- **`invalid_at`** — when this fact stopped being true (set automatically when a contradicting fact is ingested)

An edge with `invalid_at = null` is **currently true**. An edge with `invalid_at` set is **historically true** (a superseded fact).

---

## 2. The [add_episode](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/graphiti.py#788-1036) Pipeline

Every piece of information enters Graphiti via [add_episode()](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/graphiti.py#788-1036). The caller provides:
- **`episode_body`** — the raw text / JSON / message
- **`reference_time`** (datetime) — **critical**: the real-world timestamp of the event described (not the ingestion time)
- **`source`** — `EpisodeType.text | .json | .message`
- **[group_id](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#796-842)** — a partition key so multiple independent graphs can share a database

The pipeline has 6 sequential stages:

```
episode_body + reference_time
        │
        ▼
┌─────────────────────────────┐
│  1. Context Retrieval       │  ← fetch recent episodes for context
└─────────────┬───────────────┘
              │
              ▼
┌─────────────────────────────┐
│  2. Entity Extraction       │  ← LLM extracts named entities
└─────────────┬───────────────┘
              │
              ▼
┌─────────────────────────────┐
│  3. Entity Resolution       │  ← deduplicate against DB entities
└─────────────┬───────────────┘
              │
              ▼
┌─────────────────────────────┐
│  4. Edge Extraction         │  ← LLM extracts fact triples
└─────────────┬───────────────┘
              │
              ▼
┌─────────────────────────────┐
│  5. Edge Resolution &       │  ← detect duplicates & contradictions
│     Temporal Invalidation   │
└─────────────┬───────────────┘
              │
              ▼
┌─────────────────────────────┐
│  6. Persistence             │  ← write nodes, edges, embeddings
└─────────────────────────────┘
```

### Stage 1 — Context Retrieval

Before calling the LLM, Graphiti fetches the **N most recent episodes** (default: `RELEVANT_SCHEMA_LIMIT = 10`) that precede `reference_time`. These episodes are passed to all subsequent LLM prompts as `PREVIOUS_MESSAGES` to give the model disambiguation context (e.g. resolving pronouns like "she" → "Mitra").

### Stage 2 — Entity Extraction (`extract_nodes`)

LLM prompt: [prompts/extract_nodes.py](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/prompts/extract_nodes.py)

The LLM receives the episode content, the previous episodes, and an entity type schema (optional, user-defined Pydantic models). It outputs a list of extracted entity names with their types.

**Rules enforced by the prompt:**
- Dates and times are **never** extracted as entity nodes (they go on edges later)
- Pronouns are resolved to proper names using previous messages context
- Each entity gets a type ID from the schema (or falls back to the generic [Entity](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#263-565) type)
- Custom entity types can have Pydantic fields that are filled in later

### Stage 3 — Entity Resolution (`resolve_extracted_nodes`)

LLM prompt: [prompts/dedupe_nodes.py](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/prompts/dedupe_nodes.py)

For each newly extracted entity, Graphiti checks whether it already exists in the graph (using **vector similarity search** on entity name embeddings + name candidate lookup). The LLM then decides, for each extracted entity, whether it is a duplicate of any existing entity.

**The LLM prompt:**
> *"Is `NEW ENTITY` the same real-world object as any of these `EXISTING ENTITIES`?"*

Entities are merged (by UUID remapping) only if they refer to the **same real-world object**. Parent/child or semantically-related-but-distinct entities are NOT merged.

When two entities are merged, a `IS_DUPLICATE_OF` edge is also written to the graph for auditability.

### Stage 4 — Edge Extraction ([extract_edges](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/utils/maintenance/edge_operations.py#88-235))

LLM prompt: [prompts/extract_edges.py](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/prompts/extract_edges.py)

With the resolved entity list in hand, the LLM is asked to identify all **fact triples** in the episode — [(source_entity, relation_type, target_entity, fact_text, valid_at?, invalid_at?)](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#144-163).

**Key rules in the prompt:**
- `source_entity_name` and `target_entity_name` must come from the resolved entities list — other names are rejected
- [fact](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#295-329) should paraphrase (not verbatim-quote) the source text
- `valid_at` and `invalid_at` are extracted as **ISO 8601 UTC timestamps** (the LLM resolves relative phrases using `REFERENCE_TIME`)

**Time extraction rules:**
| Expression in text | Result |
|---|---|
| Present tense ("lives in") | `valid_at = reference_time`, `invalid_at = null` |
| Past event with end ("moved away in 2023") | `invalid_at = 2023-01-01T00:00:00Z` |
| No time reference | `valid_at = null`, `invalid_at = null` |
| Relative ("last week") | Resolved using `REFERENCE_TIME` |

This is the key mechanism for temporal fact extraction — the LLM converts linguistic time expressions into machine-readable timestamps.

### Stage 5 — Edge Resolution and Temporal Invalidation

This is the most complex and important stage. Source file: [utils/maintenance/edge_operations.py](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/utils/maintenance/edge_operations.py).

#### 5a. Pre-filtering (exact deduplication)
Before calling the LLM, edges with identical [(source_uuid, target_uuid, normalized_fact)](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#144-163) triples are deduplicated in Python (no LLM call needed).

#### 5b. Candidate search
For each newly extracted edge, two parallel searches run:

1. **Duplicate candidates** — `EntityEdge.get_between_nodes()` returns all existing edges connecting the same source/target pair, then filtered by hybrid semantic search on the [fact](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#295-329) text.
2. **Invalidation candidates** — A broader graph-wide `EDGE_HYBRID_SEARCH_RRF` search (BM25 + vector) finds semantically related edges anywhere in the graph, regardless of endpoints.

The reason for two separate searches: a "Mitra LIVES_IN Turin" edge could contradict "Mitra LIVES_IN San Francisco" even though these facts have different endpoints' semantics.

#### 5c. LLM contradiction detection

LLM prompt: [prompts/dedupe_edges.py](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/prompts/dedupe_edges.py)

The LLM receives two numbered lists:
- **EXISTING FACTS** (duplicate candidates, indexed 0..N-1)
- **FACT INVALIDATION CANDIDATES** (broader candidates, indexed N..M)
- **NEW FACT** (the extracted edge)

The LLM returns two lists:
- `duplicate_facts`: indices from EXISTING FACTS that are semantically identical to the new fact
- `contradicted_facts`: indices from either list that the new fact makes false

> Example: *"Mitra lives in Turin"* arriving after *"Mitra lives in San Francisco"* → the LLM marks the San Francisco edge as contradicted.

#### 5d. Temporal resolution logic

After the LLM returns its contradiction verdict, Graphiti applies **temporal sorting** to determine the direction of invalidation:

```python
# Pseudocode of resolve_edge_contradictions():
for candidate in contradicted_facts (sorted by valid_at ascending):
    if candidate.valid_at < new_fact.valid_at:
        # Old fact → set its invalid_at = new_fact.valid_at
        candidate.invalid_at = new_fact.valid_at
    elif new_fact.valid_at < candidate.valid_at:
        # New fact is actually older → set new_fact.invalid_at = candidate.valid_at
        new_fact.invalid_at = candidate.valid_at
```

**Key insight**: Graphiti doesn't just trust the order of ingestion. It uses `valid_at` (the *real-world event time*) to determine which fact supersedes which. If you ingest an older episode after a newer one (late-arriving data), Graphiti still correctly marks the older fact as invalidated by the newer one.

#### 5e. Edge outcome
After resolution, each extracted edge falls into one of three categories:
- **New edge**: no duplicate found, written to the graph as-is
- **Duplicate of existing edge**: the existing edge's `episodes[]` list is updated, no new edge created
- **Contradicted**: existing edges get their `invalid_at` set, the new fact is written

---

## 3. How Temporal Reasoning Works

Temporal reasoning in Graphiti is a collaboration between the **caller**, the **LLM**, and **rule-based logic**:

### 3.1 The `reference_time` parameter

This is the most important input for temporal accuracy. It represents **when the described events occurred**, not when you're calling [add_episode](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/graphiti.py#788-1036).

```python
# Correct: episodes with different real-world timestamps
await graphiti.add_episode(
    name="Episode 1",
    episode_body="Mitra lives in San Francisco.",
    reference_time=datetime(2022, 1, 1, tzinfo=timezone.utc),  # Jan 2022
)
await graphiti.add_episode(
    name="Episode 2",
    episode_body="Mitra moved to Turin, Italy.",
    reference_time=datetime(2022, 9, 1, tzinfo=timezone.utc),  # Sep 2022
)
```

If both had the same `reference_time`, the LLM would have no way to determine which event is more recent, and temporal invalidation would fail.

### 3.2 Absolute vs. relative time expressions

The LLM extracts two kinds of temporal information:
- **Absolute** — "In September 2022" → `valid_at = 2022-09-01T00:00:00Z`
- **Relative** — "last week", "recently", "since then" → resolved using `reference_time` as the anchor point

### 3.3 Open vs. closed intervals

| `valid_at` | `invalid_at` | Meaning |
|---|---|---|
| `null` | `null` | Timeless fact (always true, or time unknown) |
| set | `null` | Currently true since `valid_at` |
| set | set | True only from `valid_at` to `invalid_at` (historical) |
| `null` | set | Was true, ended at `invalid_at` (partial info) |

---

## 4. How Conflicting Facts Are Resolved

The conflict resolution system is a two-stage pipeline: **semantic candidate retrieval** → **LLM verdict** → **rule-based temporal assignment**.

### 4.1 What counts as a contradiction

A contradiction is when two facts cannot both be true at the same time for the same entity pair:
- *"Mitra LIVES_IN San Francisco"* vs. *"Mitra LIVES_IN Turin"* — contradictory
- *"Mitra WORKS_AT Company A"* vs. *"Mitra LIVES_IN Turin"* — NOT contradictory (different predicates)
- *"Mitra speaks Spanish"* vs. *"Mitra speaks Italian"* — NOT contradictory (can both be true)

The LLM interprets these naturally — it understands that living locations are mutually exclusive but language skills are not.

### 4.2 Why two search passes?

The dual search architecture solves the problem that contradicting facts often have different entity pairs:

- "Mitra LIVES_IN **San Francisco**" and "Mitra LIVES_IN **Turin**" share the same `source_node` but different `target_node`
- Without a graph-wide search, only same-endpoint-pair edges would be compared
- The broader invalidation-candidate search catches these cross-entity contradictions

### 4.3 Backward compatibility

If a new episode describes an event that happened *before* already-ingested data, Graphiti handles it correctly:

1. New fact has `valid_at = 2021-06-01`
2. An existing fact has `valid_at = 2022-09-01`
3. If the LLM determines they contradict → the existing (more recent) fact remains valid
4. The new (older) fact gets `invalid_at = 2022-09-01` set on it

This means Graphiti correctly represents "truth at a point in time" even when data arrives out of order.

---

## 5. Entity Node Summaries

After edges are resolved, Graphiti calls `extract_attributes_from_nodes()`.

For each entity node, the LLM generates or updates a **natural-language summary** — a compact representation of what is known about this entity based on the current episode's new facts. The summary is accumulated across episodes. This summary is stored on the [EntityNode](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#484-664) and used during deduplication to help the LLM recognize when two differently-named nodes might refer to the same entity.

---

## 6. Community Detection (Optional)

When `update_communities=True`, after each episode is processed, Graphiti runs community detection for the entities touched by the episode:
- Finds clusters of strongly connected entities
- Creates or updates [CommunityNode](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#666-842) with an LLM-generated summary
- Connects community nodes to member entities via [CommunityEdge](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#567-679)

Communities are useful for graph-level summarization and as additional search targets.

---

## 7. The Search Pipeline

Source: `search/search.py`, `search/search_config_recipes.py`

Graphiti search is a **3-stage hybrid retrieval** pipeline:

```
query text
    │
    ├─── 1. BM25 full-text search on edge.fact ──────────┐
    │                                                       ▼
    ├─── 2. Vector cosine search on fact_embedding ──► merge (RRF or node distance)
    │                                                       │
    └─── [optional node distance filter] ──────────────────┘
                                                            │
                                                            ▼
                                          3. Cross-encoder reranking
                                                            │
                                                            ▼
                                                  Top-K EntityEdge results
```

### 7.1 Stage 1: BM25 Full-Text Search
Neo4j's full-text index on `edge.fact` provides sparse keyword matching. Good for exact term hits.

### 7.2 Stage 2: Dense Vector Search
The query is embedded (same model as ingestion). Cosine similarity against pre-computed [fact_embedding](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#295-329) vectors. Good for semantic matching even with different wording.

### 7.3 Fusion: RRF (Reciprocal Rank Fusion)
The two result lists are merged by RRF — edges that rank highly in both lists are scored highest. Alternative: `NODE_DISTANCE` weighting which boosts edges connected to entities mentioned in the query.

### 7.4 Stage 3: Cross-Encoder Reranking
A cross-encoder model (`OpenAIRerankerClient`) receives (query, fact) pairs and produces fine-grained relevance scores. This is more accurate than bi-encoder embedding similarity but too slow for the full index — it runs only on the top candidates from stages 1-2.

### 7.5 Search Filters
- [group_ids](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#796-842): restrict to a namespace/partition
- `edge_uuids`: restrict to a specific set of edges (used internally during resolution)
- `valid_at` / `invalid_at` filters: retrieve only facts valid at a specific point in time
- `entity_uuids`: retrieve facts connected to specific entities

---

## 8. Clients and Extension Points

| Component | Default | Purpose |
|---|---|---|
| `LLMClient` | `OpenAIClient` | Entity/edge extraction, deduplication. Swappable for Anthropic, Gemini, Groq, Azure |
| `EmbedderClient` | `OpenAIEmbedder` | Vector embeddings for nodes and edges |
| `CrossEncoderClient` | `OpenAIRerankerClient` | Search result reranking |
| `GraphDriver` | `Neo4jDriver` | Graph persistence. Also: FalkorDB, Kuzu, Neptune |

---

## 9. Bulk Ingestion Mode

For large datasets, `add_episodes_bulk()` processes multiple episodes simultaneously:
1. Extracts all nodes and edges from all episodes in parallel
2. Deduplicates nodes **in-memory** across all episodes (avoids N×M DB calls)
3. Resolves against the graph once per entity (not once per episode)
4. Writes all data in a single bulk transaction

---

## 10. Data Flow Summary

```
User calls add_episode(text, reference_time=T)
    │
    ├── Retrieve last 10 episodes before T
    │
    ├── LLM: extract entities {Mitra, Turin, Italy}
    │
    ├── Search DB for existing entities → deduplicate with LLM
    │       "Mitra" found → reuse existing node UUID
    │
    ├── LLM: extract edges
    │       (Mitra) -[LIVES_IN valid_at=T]→ (Turin)
    │       (Mitra) -[LOCATED_IN]→ (Italy)
    │
    ├── For each edge:
    │   ├── Search 1: existing edges between same nodes
    │   ├── Search 2: semantically similar edges anywhere in graph
    │   │       → finds "Mitra LIVES_IN San Francisco" (valid_at < T)
    │   ├── LLM: "does new fact contradict any existing facts?"
    │   │       → YES, San Francisco edge is contradicted
    │   └── Temporal resolution:
    │           → San Francisco edge.invalid_at = T
    │           → Turin edge written as new active fact
    │
    ├── Update entity summaries
    │
    ├── Save all to Neo4j (bulk transaction)
    │
    └── Return AddEpisodeResults
```

---

## 11. Key Design Principles

1. **Non-destructive updates** — Old facts are never deleted. They are *expired* (given an `invalid_at`). The full history is always queryable.

2. **Reference time is truth** — The caller is responsible for providing the timestamp of the *event*, not the ingestion time. This is what makes late-arriving data work correctly.

3. **LLM as reasoner, not storage** — The LLM is used only for extraction and semantic judgments. All temporal arithmetic (which edge is older, which gets expired) is done deterministically in Python.

4. **Entity identity is a hard problem** — Graphiti uses a two-phase approach: first a vector similarity pre-filter to find candidates, then an LLM call for final verdict. This avoids both false positives (merging distinct entities) and false negatives (failing to merge aliases).

5. **Embeddings are first-class** — Every entity edge has a [fact_embedding](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/edges.py#295-329). Every entity node has a [name_embedding](file:///Users/heymitra/Develop/graphiti/graphiti/graphiti/graphiti_core/nodes.py#500-528). These are computed at write time so search is purely a lookup operation.
