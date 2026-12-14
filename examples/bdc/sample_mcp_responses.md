# Sample MCP responses (BDC example)

What the BDC bot's two MCP servers return to the agent, captured 2026-10-04 by calling them directly
(MCP `tools/call`, no r-assist in between); the keyword search and the unreachable-server errors were
recaptured 2026-10-07, and dug_mcp's on 2026-12-10 from its new server (dug-kg). These are the raw tool results the agent reads before it writes an answer; the
API responses built from them are in [sample_responses.md](sample_responses.md).

Shortened to stay readable: lists keep a few of their items and a `// … N more` comment, and long text
and URLs are cut with `…`. The `//` comments are explanations, not part of the JSON.

## The servers

Both are listed in [mcp_servers.yaml](mcp_servers.yaml); the agent gets every tool they offer.

| Server | Tool | Arguments (* required) |
|---|---|---|
| `r_doc_mcp` (r-doc-mcp, the BDC docs) | `search_docs` | `query*`, `k`, `mode`, `doc_type`, `date_from`, `date_to` |
| `dug_mcp` (the Dug knowledge graph) | `find_studies` | `concepts`, `query`, `program`, `max_tier`, `limit`, `offset`, `compact` |
| | `find_variables` | `concepts`, `query`, `program`, `max_tier`, `limit`, `offset`, `group_repeats`, `compact` |
| | `find_cohort` | `groups*`, `program`, `max_tier`, `limit`, `compact` |
| | `search_concepts` | `query*`, `limit` |
| | `explain_concept` | `concept_id*`, `per_predicate`, `predicates` |
| | `get_study` | `study_id*`, `max_datasets`, `compact` |
| | `get_variable` | `variable_id*`, `compact` |
| | `list_programs` | |

## The envelope

Every call returns an MCP `CallToolResult`. The data is JSON inside text blocks:

```jsonc
{
  "content": [
    {"type": "text", "text": "{\"content\": \"Accessing and managing data …\", \"metadata\": {…}, \"score\": 0.68}"}
    // r_doc_mcp: one text block per chunk; dug_mcp: always one block
  ],
  "isError": false                    // true only when the tool itself failed (see Errors)
                                      // no "structuredContent": neither server sends it; for dug_mcp,
                                      // r-assist's interceptors.py adds {"kg": …} there (see the end)
}
```

The examples below show each text block decoded.

## r_doc_mcp: search_docs

### Embedding search (the default)

`{"query": "What is PIC-SURE and what can I do with it?", "k": 3}`: 3 blocks, one per chunk.

```jsonc
// block 1 of 3
{
  "content": "Accessing and managing data across various types and formats can be challenging. The Patient-Centered Information Commons: Standardized Unification of Research Elements (PIC-SURE) is a tool designed to address this challenge …",
                                      // the chunk's text (1,639 characters here)
  "metadata": {
    "doc_type": "docs",               // docs, page, faq, video, fellow, update or event
    "hierarchy": "What is the PIC-SURE API?",  // the chunk's headings, joined with ", "
    "source": "written-documentation/…/what-is-the-pic-sure-api.md",  // path in the source repo
    "page_url": "https://github.com/stagecc/bdc-gitbook/blob/HEAD/written-documentation/…/what-is-the-pic-sure-api.md",
    "contextualized_chunk": "This chunk provides an overview of the PIC-SURE API, detailing its purpose, functionality … Accessing and managing data across various types and formats can be challenging. …"
                                      // a summary written by r-doc-builder, then the whole content again:
                                      // the agent reads each chunk's text twice
  },
  "score": 0.684                      // embedding mode: a distance, lower = closer
}
// … 2 more chunks, scores 0.733 and 0.775
```

r-assist builds the response's `sources` from this metadata: one entry per `page_url`, titled from
`title`, else the first heading in `hierarchy`, with `doc_type` as the type.

### Keyword search

`{"query": "picsure open access authorized access", "mode": "keyword", "k": 3}`: same block shape.
"picsure" matches "PIC-SURE" because keyword mode ignores case and punctuation. Recaptured 2026-10-07:
keyword mode now counts whole words only, so "access" no longer scores inside "accessing" and the
scores dropped (they were 33, 32 and 28).

```jsonc
{
  "content": "**Maintaining and Versioning CWL on External Tool Repositories:** [This tutorial](https://sb-biodatacatalyst.readme.io/docs/maintaining-and-versioning-cwl-on-external-tool-repositories) presents best practices …",
                                      // 2,857 characters: chunk size depends on the source document
  "metadata": {
    "doc_type": "docs",
    "hierarchy": "2021-07-09 BioData Catalyst Ecosystem Release Notes, **Introduction**, **New user support materials and documentation**",
    "source": "written-documentation/release-notes/2021-07-09-biodata-catalyst-ecosystem-release-notes.md",
    "page_url": "https://github.com/stagecc/bdc-gitbook/blob/HEAD/written-documentation/release-notes/2021-07-09-biodata-catalyst-ecosystem-release-notes.md",
    "contextualized_chunk": "…"
  },
  "score": 28.0                       // keyword mode: how often the query's words occur as whole words
                                      // (close misspellings count too), higher = better
}
// … 2 more chunks, scores 24.0 and 12.0
```

### Date-filtered search over events

`{"query": "BDC events", "doc_type": "event", "date_from": "2026-06-01", "k": 3}`. Events, updates
and fellows are searched only when `doc_type` names them; dated chunks carry the date.

```jsonc
{
  "content": "Join us for 20-minute tour introducing BDC-Seven Bridges for new and experienced users. …",
  "metadata": {
    "doc_type": "event",
    "title": "BDC Community Half-Hour: BDC-Seven Bridges: From Getting Started to Advanced Workflows",
                                      // the event chunks have one, the docs chunks above don't
                                      // (r-assist then titles the source from hierarchy)
    "date": "2026-12-16",             // what date_from/date_to compare against
    "date_num": 20261216,             // the same date as a number
    "hierarchy": "",
    "source": "2026/12/community-hours/index.mdx",
    "page_url": "https://github.com/stagecc/bdc-web/blob/HEAD/apps/site/src/content/events/2026/12/community-hours/index.mdx",
    "contextualized_chunk": "…"
  },
  "score": 0.919
}
// … 2 more chunks: 2026-08-26 (score 0.986) and 2026-10-14 (1.259); ranked by relevance, not date
```

## dug_mcp: the knowledge graph

Each Dug tool returns its own JSON shape in a single block; every tool's description lists its
fields. Every search result has `resolved_concepts` (what each term became) and `warnings` (a term
swapped for a near match, or why a result is empty). Ids carry a `dbGaP:` prefix, and some variable
ids are %-escaped (`dbGaP:phs003461_rc-rg4%3Ahcn_asthmayn_48month.v1.p1`).

### find_studies

`{"query": "asthma", "limit": 5}`: the studies whose own description is about the concept first,
then by number of linked variables, plus the studies whose name or description contains the
query (19,206 characters).

```jsonc
{
  "resolved_concepts": [{"id": "MONDO:0004979", "name": "asthma", "category": "biolink:Disease",
                         "n_variables": 1149, "hub": false,  // hub: too generic to search on
                         "match": {"method": "local_exact", "field": "name"}, "term": "asthma"}],
  "program": null,
  "total": 99,                        // studies matched; page with offset
  "offset": 0,
  "studies": [
    {
      "id": "dbGaP:phs004733.v1.p1",
      "name": "Childhood Asthma Management Program (CAMP-BioLINCC)",
      "link": "https://www.ncbi.nlm.nih.gov/projects/gap/cgi-bin/study.cgi?study_id=phs004733.v1.p1",
      "programs": ["BioLINCC"],
      "has_description": true,
      "about_concept": true,          // its own description mentions asthma
      "n_variables": 124,             // its variables linked to the concept (not the study's size)
      "n_tier1": 124,
      "study_evidence": [{"via": "study_mentions", "concept": {"id": "MONDO:0004979", "name": "asthma"},
                          "matched_spans": ["Asthma", "asthma"], "span_fields": ["description"],
                          "lexical_support": "exact", "confidence_tier": 1, "score": 0.898}],
      "top_variables": [              // up to 3, one per distinct question
        {"id": "dbGaP:phs004733_AA129.v1.p1", "name": "29  Child has prescribed asthma med",
         "description": "( aa1 ) - 29 child has prescribed asthma med", "relevance_score": 0.899,
         "evidence_paths": [{"via": "mentions", "concept": {"id": "MONDO:0004979", "name": "asthma"},
                             "matched_spans": ["asthma", "asthma med"], /* … */ "confidence_tier": 1}]}
        // … 2 more
      ]
    }
    // … 4 more studies
  ],
  "title_matches": [                  // names or descriptions containing "asthma", concepts aside
    {"id": "dbGaP:phs000166.v2.p1",
     "name": "National Heart, Lung, and Blood Institute SNP Health Association Asthma Resource Project (SHARP)",
     "link": "https://www.ncbi.nlm.nih.gov/projects/gap/cgi-bin/study.cgi?study_id=phs000166.v2.p1",
     "programs": ["Parent"]}
    // … 7 more
  ],
  "warnings": []
}
```

### explain_concept

`{"concept_id": "MONDO:0004979", "per_predicate": 3}`: asthma's neighbours in ROBOKOP, grouped by
predicate and direction (20,881 characters).

```jsonc
{
  "concept": {"id": "MONDO:0004979", "name": "asthma", "category": "biolink:Disease", "n_variables": 1149, "hub": false},
  "relationships": [                  // 17 here; edges that do NOT hold ("negated": true) come first
    {
      "predicate": "biolink:causes",
      "direction": "incoming",        // neighbour -> asthma
      "total": 45,                    // all such edges; per_predicate of them are listed
      "edges": [
        {"subject": "CHEBI:100241", "object": "MONDO:0004979",
         "neighbor": {"id": "CHEBI:100241", "name": "Ciprofloxacin", "category": "biolink:SmallMolecule",
                      "n_variables": 0},   // > 0: usable in find_variables / find_studies
         "primary_knowledge_source": "infores:sider", "aggregator_knowledge_source": ["infores:hetionet"],
         "knowledge_level": "not_provided", "agent_type": "not_provided"}
        // … 2 more
      ]
    }
    // … 16 more
  ],
  "warnings": []
}
```

### What r-assist adds: the kg

For `dug_mcp` calls, `interceptors.py` (named in mcp_servers.yaml) turns results like these into a
trimmed graph and adds it to the result as `structuredContent`, with the studies the result names as
sources. The text the agent reads is unchanged. Ids lose their `dbGaP:` prefix and %-escapes. A study
is linked only through its variables, so a study's own description (`study_evidence`) and title
matches aren't drawn; `search_concepts`, `get_study` and `list_programs` get no graph.

```jsonc
// the find_studies result above, after the interceptor
{
  "content": [{"type": "text", "text": "{\"resolved_concepts\": …}"}],  // unchanged
  "isError": false,
  "structuredContent": {
    "kg": {
      "tool": "find_studies",
      "args": {"query": "asthma", "limit": 5},
      "label": "asthma studies",
      "seeds": ["MONDO:0004979"],     // the concepts its terms resolved to
      "nodes": [{"id": "phs004733_AA129.v1.p1", "name": "29  Child has prescribed asthma med", "type": "variable",
                 "description": "( aa1 ) - 29 child has prescribed asthma med"},
                {"id": "phs004733.v1.p1", "name": "Childhood Asthma Management Program (CAMP-BioLINCC)", "type": "study"},
                {"id": "MONDO:0004979", "name": "asthma", "type": "concept", "category": "biolink:Disease"} /* … 18 more */],
      "edges": [{"subject": "phs004733_AA129.v1.p1", "object": "phs004733.v1.p1"},
                {"subject": "phs004733_AA129.v1.p1", "object": "MONDO:0004979"} /* … 28 more */]
    },
    "sources": {"dug": [{"title": "Childhood Asthma Management Program (CAMP-BioLINCC)",
                         "link": "https://www.ncbi.nlm.nih.gov/projects/gap/cgi-bin/study.cgi?study_id=phs004733.v1.p1",
                         "type": "dbgap-study"} /* … 10 more: the studies, then the title matches */]}
  }
}
```

r-assist collects these into the API response's `kg` list. The agent never sees them: the MCP adapter
passes `structuredContent` to LangChain as the tool message's artifact, which isn't sent to the model.

## Errors

Three kinds, and r-assist logs each with the tool name and arguments. The first two come from a
server that answered:

```jsonc
// soft failure: a normal result whose JSON holds "error". get_study {"study_id": "phs999999"}
{
  "content": [{"type": "text", "text": "{\n  \"error\": \"study phs999999 not found\"\n}"}],
  "isError": false                    // a missing argument is a hard failure instead (isError true)
}
```

```jsonc
// hard failure: isError true. search_docs while the embedding server (Ollama) was down,
// as recorded in the r-assist log
{
  "content": [{"type": "text", "text": "Error executing tool search_docs: Failed to connect to Ollama. Please check that Ollama is downloaded, running and accessible. https://ollama.com/download"}],
  "isError": true                     // r-assist retries once, then the agent gets the error text
}
```

The third is a server that doesn't answer at all, so there is no MCP result: r-assist writes the tool
result itself (captured 2026-10-07).

```jsonc
// unreachable mid-session: dug_mcp went down after r-assist loaded its tools. The call fails twice
// (r-assist retries once), then the agent gets this as the tool result instead of the request failing,
// and r-assist re-checks the servers at once
"Error: search_concepts failed (ConnectError: All connection attempts failed); its server may be down."
```

```jsonc
// unreachable at startup or at a re-check: dug_mcp's tools aren't loaded. Each name in its stand_ins
// (mcp_servers.yaml) is a tool that returns only this, so a question the prompt routes to Dug gets an
// error to follow instead of an answer improvised from the docs
"Error: the dug_mcp service is unavailable right now. Tell the user; do not fill in its part of the answer from other tools."
```

In every case the agent sees the error text. `prompts.yaml` tells it to say the service is unavailable
and not guess. It doesn't always comply: on 2026-10-04, with `search_docs` failing as
above, it still added a general description of BDC to its "I can't access the documentation" answer.
For the unreachable cases, see example 13 in [sample_responses.md](sample_responses.md).
