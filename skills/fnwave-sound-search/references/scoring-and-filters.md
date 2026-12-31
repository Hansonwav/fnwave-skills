# FnWave Search Scoring & Filter Reference

## How FnWave Scores Candidates

FnWave returns unified `0–100` scores on each sound asset:

- **`scores.final`**: The primary ranking score returned by FnWave (`search_score`) — fuses lexical, Smart Search expansion coverage, CLAP semantic audio similarity, DSP acoustic match, and UCS alignment.
- **`scores.ordinary`**: Score from Ordinary Search (`smart=false, semantic=false`), driven by filename/metadata FTS5 matching and query-plan translation.
- **`scores.smart`**: Overall score from Smart Search (`smart=true, semantic=true`), which runs local `FnWave AI` query expansion + weighted recall + CLAP semantic audio vectors + UCS scoring.
- **`scores.smart_lexical`**: Absolute `0–100` Smart Search term/concept coverage score before CLAP fusion.
- **`scores.semantic`**: CLAP text-to-audio semantic similarity (`0–100`). Especially reliable for opaque filenames (e.g., `REC_0421.wav`).
- **`scores.dsp`**: Acoustic profile score when the query mentions physical properties (e.g., bright, dark, short, punchy, noisy).

## Channel Provenance (`channels_hit`)

- `["ordinary", "smart"]` — **Dual-channel hit**: ranked in the top Ordinary results *and* top Smart results. Strong signal that both filename/metadata and audio semantics agree.
- `["smart"]` — Found via LLM query expansion + CLAP audio semantics (great for conceptual descriptions and opaque filenames).
- `["ordinary"]` — Exact lexical/filename match from Ordinary Search.

## Supported `--filters` JSON Schema

Pass `--filters` as a compact JSON object matching FnWave's sound table filter contract:

```json
{
  "duration": {"min": 0.3, "max": 5.0},
  "sampleRate": {"values": [48000, 96000]},
  "channels": {"values": [2]},
  "fileFormat": {"values": ["wav"]},
  "ucsCategory": {"values": ["DOORS", "IMPACTS"]}
}
```

Common filter fields: `duration`, `sampleRate`, `channels`, `bitDepth`, `fileFormat`, `category`, `subcategory`, `tags`, `library`, `ucsCatid`, `ucsCategory`, `ucsSubcategory`, `score`.

## Connection Overrides

By default `fnwave_search.py` auto-discovers the running local FnWave sidecar via `agent-bridge.json`.
Override explicitly when targeting a custom dev instance:

- `--url http://127.0.0.1:<port> --token <bearer-token>`
- Or environment variables `FNWAVE_API_URL` and `FNWAVE_API_TOKEN`
- Or custom discovery file path via `--bridge-file` / `FNWAVE_AGENT_BRIDGE_FILE`
